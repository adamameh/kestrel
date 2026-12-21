"""Human approval queue (hard rule 11).

States: PENDING -> APPROVED | REJECTED | EXPIRED, and APPROVED -> CONSUMED.
* Only a HUMAN principal on the configured approver list may decide; approver ids
  may not collide with agent ids.
* Decisions are final. Requests expire (default 24h) and expiry is checked on
  every read and transition.
* An approval authorises exactly one execution: the requesting agent must
  ``consume`` it, which prevents replay.
* Every step, including refused attempts, is audited.

Storage sits behind ``ApprovalStore``. Requests and decisions are separate records
so the store can keep decisions where the runtime cannot write them (Firestore:
a database the orchestrator can only read). Status is computed from both, with one
code path for every store:

    consumed -> CONSUMED; decision made before expiry -> APPROVED/REJECTED;
    now >= expires_at -> EXPIRED; else PENDING.

Principal identity here is asserted by the caller. Real identity (IAP) arrives
with the Command Center in Phase 6.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta
from enum import StrEnum
from typing import NoReturn, Protocol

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
    "ApprovalStore",
    "ConsumeOutcome",
    "DecisionRecord",
    "InMemoryApprovalStore",
    "Principal",
    "PrincipalKind",
    "RequestRecord",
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


class RequestRecord(BaseModel):
    """What the runtime writes. It never holds the decision."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, max_length=128)
    requested_by: str
    action: str = Field(min_length=1, max_length=128)
    payload: dict[str, JsonValue]
    reason: str = Field(min_length=1, max_length=2000)
    created_at: UtcDatetime
    expires_at: UtcDatetime
    consumed_at: UtcDatetime | None = None
    consumed_by_run: str | None = None
    expiry_logged: bool = False


class DecisionRecord(BaseModel):
    """What a human approver writes. Create-only: a decision is never changed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, max_length=128)
    approve: bool
    decided_by: str = Field(min_length=1, max_length=128)
    decided_at: UtcDatetime
    note: str | None = Field(default=None, max_length=2000)


class ConsumeOutcome(StrEnum):
    CONSUMED = "consumed"
    UNKNOWN = "unknown"
    NOT_REQUESTER = "not_requester"
    ALREADY_CONSUMED = "already_consumed"


class ApprovalStore(Protocol):
    def create_request(self, rec: RequestRecord) -> None:
        """Store a new request; raise if the id already exists."""
        ...

    def get_request(self, request_id: str) -> RequestRecord | None: ...

    def unconsumed_requests(self) -> Sequence[RequestRecord]: ...

    def get_decision(self, request_id: str) -> DecisionRecord | None: ...

    def create_decision(self, rec: DecisionRecord) -> bool:
        """Atomically store the decision if none exists. False if one already does."""
        ...

    def mark_expiry_logged(self, request_id: str) -> bool:
        """Atomically set ``expiry_logged``. True only for the first caller."""
        ...

    def consume(
        self, request_id: str, *, agent_id: str, run_id: str | None, now: datetime
    ) -> ConsumeOutcome:
        """Atomically mark consumed if the requester matches and it is not yet consumed.

        The caller has already checked the decision (decisions are create-only, so a
        check outside the transaction cannot be invalidated).
        """
        ...


class InMemoryApprovalStore:
    def __init__(self) -> None:
        self._reqs: dict[str, RequestRecord] = {}
        self._decisions: dict[str, DecisionRecord] = {}
        self._lock = threading.Lock()

    def create_request(self, rec: RequestRecord) -> None:
        with self._lock:
            if rec.id in self._reqs:
                raise ApprovalError(f"duplicate request id {rec.id}")
            self._reqs[rec.id] = rec

    def get_request(self, request_id: str) -> RequestRecord | None:
        with self._lock:
            r = self._reqs.get(request_id)
            return None if r is None else r.model_copy(deep=True)

    def unconsumed_requests(self) -> tuple[RequestRecord, ...]:
        with self._lock:
            return tuple(
                r.model_copy(deep=True) for r in self._reqs.values() if r.consumed_at is None
            )

    def get_decision(self, request_id: str) -> DecisionRecord | None:
        with self._lock:
            return self._decisions.get(request_id)

    def create_decision(self, rec: DecisionRecord) -> bool:
        with self._lock:
            if rec.id in self._decisions:
                return False
            self._decisions[rec.id] = rec
            return True

    def mark_expiry_logged(self, request_id: str) -> bool:
        with self._lock:
            r = self._reqs.get(request_id)
            if r is None or r.expiry_logged:
                return False
            self._reqs[request_id] = r.model_copy(update={"expiry_logged": True})
            return True

    def consume(
        self, request_id: str, *, agent_id: str, run_id: str | None, now: datetime
    ) -> ConsumeOutcome:
        with self._lock:
            r = self._reqs.get(request_id)
            if r is None:
                return ConsumeOutcome.UNKNOWN
            if r.requested_by != agent_id:
                return ConsumeOutcome.NOT_REQUESTER
            if r.consumed_at is not None:
                return ConsumeOutcome.ALREADY_CONSUMED
            self._reqs[request_id] = r.model_copy(
                update={"consumed_at": now, "consumed_by_run": run_id}
            )
            return ConsumeOutcome.CONSUMED


def effective_status(
    req: RequestRecord, decision: DecisionRecord | None, now: datetime
) -> ApprovalStatus:
    if req.consumed_at is not None:
        return ApprovalStatus.CONSUMED
    if decision is not None and decision.decided_at < req.expires_at:
        return ApprovalStatus.APPROVED if decision.approve else ApprovalStatus.REJECTED
    if now >= req.expires_at:
        return ApprovalStatus.EXPIRED
    return ApprovalStatus.PENDING


def _view(req: RequestRecord, decision: DecisionRecord | None, now: datetime) -> ApprovalRequest:
    status = effective_status(req, decision, now)
    decided = decision is not None and decision.decided_at < req.expires_at
    return ApprovalRequest(
        id=req.id,
        requested_by=req.requested_by,
        action=req.action,
        payload=req.payload,
        reason=req.reason,
        created_at=req.created_at,
        expires_at=req.expires_at,
        status=status,
        decided_by=decision.decided_by if decided and decision else None,
        decided_at=decision.decided_at if decided and decision else None,
        note=decision.note if decided and decision else None,
    ).model_copy(deep=True)


class ApprovalQueue:
    """Transitions and audit. Storage is an ``ApprovalStore`` (in-memory by default)."""

    def __init__(  # noqa: PLR0913 - explicit wiring
        self,
        registry: Registry,
        audit: AuditLog,
        clock: Clock,
        *,
        approvers: Iterable[str],
        ttl: timedelta = DEFAULT_TTL,
        store: ApprovalStore | None = None,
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
        self._store: ApprovalStore = store if store is not None else InMemoryApprovalStore()

    def _load(self, request_id: str, now: datetime) -> ApprovalRequest | None:
        req = self._store.get_request(request_id)
        if req is None:
            return None
        view = _view(req, self._store.get_decision(request_id), now)
        if view.status is ApprovalStatus.EXPIRED and self._store.mark_expiry_logged(req.id):
            self._audit.append(
                actor="system",
                action="approval.expire",
                inputs={"id": req.id},
                outcome="expired",
            )
        return view

    def submit(
        self, *, requested_by: str, action: str, payload: Mapping[str, JsonValue], reason: str
    ) -> ApprovalRequest:
        self._registry.agent(requested_by)  # must be a registered agent
        now = self._clock.now()
        rec = RequestRecord(
            id=uuid.uuid4().hex,
            requested_by=requested_by,
            action=action,
            payload=dict(payload),
            reason=reason,
            created_at=now,
            expires_at=now + self._ttl,
        )
        self._store.create_request(rec)
        self._audit.append(
            actor=requested_by,
            action="approval.submit",
            inputs={"id": rec.id, "action": action},
            outcome="pending",
        )
        return _view(rec, None, now)

    def get(self, request_id: str) -> ApprovalRequest:
        view = self._load(request_id, self._clock.now())
        if view is None:
            raise ApprovalError(f"unknown request {request_id}")
        return view

    def pending(self) -> tuple[ApprovalRequest, ...]:
        now = self._clock.now()
        views = [self._load(r.id, now) for r in self._store.unconsumed_requests()]
        return tuple(v for v in views if v is not None and v.status is ApprovalStatus.PENDING)

    def _refuse_decision(
        self, request_id: str, approver: Principal, approve: bool, why: str
    ) -> NoReturn:
        self._audit.append(
            actor=approver.id,
            action="approval.decide",
            inputs={"id": request_id, "approve": approve},
            outcome=f"refused:{why}",
        )
        raise ApprovalError(f"decision refused: {why}")

    def decide(
        self, request_id: str, *, approver: Principal, approve: bool, note: str | None = None
    ) -> ApprovalRequest:
        now = self._clock.now()
        view = self._load(request_id, now)
        if view is None:
            self._refuse_decision(request_id, approver, approve, "unknown_request")
        elif approver.kind is not PrincipalKind.HUMAN:
            self._refuse_decision(request_id, approver, approve, "not_human")
        elif approver.id not in self._approvers:
            self._refuse_decision(request_id, approver, approve, "not_an_approver")
        elif view.status is not ApprovalStatus.PENDING:
            self._refuse_decision(request_id, approver, approve, f"not_pending:{view.status.value}")
        rec = DecisionRecord(
            id=request_id, approve=approve, decided_by=approver.id, decided_at=now, note=note
        )
        if not self._store.create_decision(rec):  # lost a race with another approver
            self._refuse_decision(request_id, approver, approve, "already_decided")
        status = ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
        self._audit.append(
            actor=approver.id,
            action="approval.decide",
            inputs={"id": request_id, "approve": approve},
            outcome=status.value,
        )
        return self.get(request_id)

    def consume(
        self, request_id: str, *, agent_id: str, run_id: str | None = None
    ) -> ApprovalRequest:
        """Mark an approval as used. Only the requester, only once, only if APPROVED.

        The final check-and-set is one atomic store operation, so two concurrent
        callers can never both succeed.
        """
        now = self._clock.now()
        view = self._load(request_id, now)
        outcome: ConsumeOutcome | None = None
        if view is not None and view.status is ApprovalStatus.APPROVED:
            outcome = self._store.consume(request_id, agent_id=agent_id, run_id=run_id, now=now)
        ok = outcome is ConsumeOutcome.CONSUMED
        inputs: dict[str, JsonValue] = {"id": request_id}
        if run_id is not None:
            inputs["run_id"] = run_id
        self._audit.append(
            actor=agent_id,
            action="approval.consume",
            inputs=inputs,
            outcome="consumed" if ok else "refused",
        )
        if not ok:
            raise ApprovalError("approval not consumable by this agent")
        return self.get(request_id)
