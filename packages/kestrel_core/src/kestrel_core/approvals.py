"""Human approval queue (hard rule 11).

States: PENDING -> APPROVED | REJECTED | EXPIRED, and APPROVED -> CONSUMED.
* Only a HUMAN principal on the configured approver list may decide; approver ids
  may not collide with agent ids.
* Decisions are final. Requests expire (default 24h) and expiry is checked on
  every read and transition.
* An approval authorises exactly one execution: the requesting agent must
  ``consume`` it, which prevents replay.
* Every step, including refused attempts, is audited.

Principal identity here is asserted by the caller. Real identity (IAP) arrives
with the Command Center in Phase 6.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from kestrel_core.audit import AuditLog
from kestrel_core.clock import Clock
from kestrel_core.domain_types import UtcDatetime
from kestrel_core.errors import ApprovalError
from kestrel_core.registry import Registry

__all__ = [
    "DEFAULT_TTL",
    "ApprovalQueue",
    "ApprovalRequest",
    "ApprovalStatus",
    "Principal",
    "PrincipalKind",
]

DEFAULT_TTL = timedelta(hours=24)


class PrincipalKind(StrEnum):
    HUMAN = "human"
    AGENT = "agent"


class Principal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, max_length=128)
    kind: PrincipalKind


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    CONSUMED = "consumed"


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    requested_by: str
    action: str = Field(min_length=1, max_length=128)
    payload: dict[str, JsonValue]
    reason: str = Field(min_length=1, max_length=2000)
    created_at: UtcDatetime
    expires_at: UtcDatetime
    status: ApprovalStatus = ApprovalStatus.PENDING
    decided_by: str | None = None
    decided_at: UtcDatetime | None = None
    note: str | None = None


class ApprovalQueue:
    """In-memory queue. A Firestore implementation must keep the same transitions."""

    def __init__(
        self,
        registry: Registry,
        audit: AuditLog,
        clock: Clock,
        approvers: Iterable[str],
        ttl: timedelta = DEFAULT_TTL,
    ) -> None:
        self._approvers = frozenset(approvers)
        if not self._approvers:
            raise ValueError("at least one human approver is required")
        clash = [a for a in self._approvers if registry.has_agent(a)]
        if clash:
            raise ValueError(f"approver ids collide with agent ids: {sorted(clash)}")
        if ttl <= timedelta(0):
            raise ValueError("ttl must be positive")
        self._registry = registry
        self._audit = audit
        self._clock = clock
        self._ttl = ttl
        self._reqs: dict[str, ApprovalRequest] = {}
        self._lock = threading.Lock()

    def _expire_if_due(self, req: ApprovalRequest, now: datetime) -> ApprovalRequest:
        if req.status is ApprovalStatus.PENDING and now >= req.expires_at:
            req = req.model_copy(update={"status": ApprovalStatus.EXPIRED})
            self._reqs[req.id] = req
            self._audit.append(
                actor="system",
                action="approval.expire",
                inputs={"id": req.id},
                outcome="expired",
            )
        return req

    def submit(
        self, *, requested_by: str, action: str, payload: Mapping[str, JsonValue], reason: str
    ) -> ApprovalRequest:
        self._registry.agent(requested_by)  # must be a registered agent
        now = self._clock.now()
        req = ApprovalRequest(
            id=uuid.uuid4().hex,
            requested_by=requested_by,
            action=action,
            payload=dict(payload),
            reason=reason,
            created_at=now,
            expires_at=now + self._ttl,
        )
        with self._lock:
            self._reqs[req.id] = req
        self._audit.append(
            actor=requested_by,
            action="approval.submit",
            inputs={"id": req.id, "action": action},
            outcome="pending",
        )
        return req.model_copy(deep=True)

    def get(self, request_id: str) -> ApprovalRequest:
        with self._lock:
            req = self._reqs.get(request_id)
            if req is None:
                raise ApprovalError(f"unknown request {request_id}")
            return self._expire_if_due(req, self._clock.now()).model_copy(deep=True)

    def pending(self) -> tuple[ApprovalRequest, ...]:
        now = self._clock.now()
        with self._lock:
            reqs = [self._expire_if_due(r, now) for r in list(self._reqs.values())]
        return tuple(r.model_copy(deep=True) for r in reqs if r.status is ApprovalStatus.PENDING)

    def decide(
        self, request_id: str, *, approver: Principal, approve: bool, note: str | None = None
    ) -> ApprovalRequest:
        now = self._clock.now()
        with self._lock:
            req = self._reqs.get(request_id)
            refusal: str | None = None
            if req is None:
                refusal = "unknown_request"
            elif approver.kind is not PrincipalKind.HUMAN:
                refusal = "not_human"
            elif approver.id not in self._approvers:
                refusal = "not_an_approver"
            else:
                req = self._expire_if_due(req, now)
                if req.status is not ApprovalStatus.PENDING:
                    refusal = f"not_pending:{req.status.value}"
            if refusal is not None:
                self._audit.append(
                    actor=approver.id,
                    action="approval.decide",
                    inputs={"id": request_id, "approve": approve},
                    outcome=f"refused:{refusal}",
                )
                raise ApprovalError(f"decision refused: {refusal}")
            assert req is not None  # noqa: S101 - narrowed above; for mypy
            status = ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
            req = req.model_copy(
                update={
                    "status": status,
                    "decided_by": approver.id,
                    "decided_at": now,
                    "note": note,
                }
            )
            self._reqs[req.id] = req
            self._audit.append(
                actor=approver.id,
                action="approval.decide",
                inputs={"id": request_id, "approve": approve},
                outcome=status.value,
            )
            return req.model_copy(deep=True)

    def consume(self, request_id: str, *, agent_id: str) -> ApprovalRequest:
        """Mark an approval as used. Only the requester, only once, only if APPROVED."""
        with self._lock:
            req = self._reqs.get(request_id)
            if (
                req is None
                or req.requested_by != agent_id
                or (req.status is not ApprovalStatus.APPROVED)
            ):
                self._audit.append(
                    actor=agent_id,
                    action="approval.consume",
                    inputs={"id": request_id},
                    outcome="refused",
                )
                raise ApprovalError("approval not consumable by this agent")
            req = req.model_copy(update={"status": ApprovalStatus.CONSUMED})
            self._reqs[req.id] = req
            self._audit.append(
                actor=agent_id,
                action="approval.consume",
                inputs={"id": request_id},
                outcome="consumed",
            )
            return req.model_copy(deep=True)
