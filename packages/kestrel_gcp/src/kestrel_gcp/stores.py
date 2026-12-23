"""Firestore-backed safety stores. Each implements the kestrel_core protocol of the
same name and keeps every guarantee of its in-memory version (tests/gcp/).

Database layout (two named databases, so IAM can separate who writes what):
* control (humans write; services read): ``kill_switches/{scope}``,
  ``approval_decisions/{id}``.
* runtime (orchestrator writes): ``budgets/{agent}__{day}__{kind}``,
  ``approval_requests/{id}``.

Decimals are stored as strings (exact); timestamps as ISO-8601 UTC strings.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

from kestrel_core.approvals import ConsumeOutcome, DecisionRecord, RequestRecord
from kestrel_core.budgets import BudgetKey
from kestrel_core.domain_types import ensure_utc
from kestrel_core.errors import ApprovalError
from kestrel_core.kill_switch import FORECASTING_SCOPE
from kestrel_gcp.docstore import DocStore, Txn, check_id

__all__ = [
    "DEFAULT_TEAMS",
    "FirestoreApprovalStore",
    "FirestoreBudgetStore",
    "FirestoreKillSwitchStore",
]

# Kill-switch scopes besides global, seeded by scripts/seed_kill_switches.py: the
# CLAUDE.md teams and the forecast jobs.
DEFAULT_TEAMS: Final = ("research", "web", "trading", "opportunities", FORECASTING_SCOPE)

KILL_SWITCHES: Final = "kill_switches"
BUDGETS: Final = "budgets"
REQUESTS: Final = "approval_requests"
DECISIONS: Final = "approval_decisions"
ZERO: Final = Decimal(0)


class FirestoreKillSwitchStore:
    """Fail closed: ``KillSwitches`` treats None (missing doc, malformed value) and any
    raised error (including the bounded timeout) as HALTED."""

    def __init__(
        self,
        docs: DocStore,
        *,
        timeout: float = 2.0,
        now: Callable[[], datetime] | None = None,
        actor: str = "unknown",
    ) -> None:
        self._docs = docs
        self._timeout = timeout
        self._now = now
        self._actor = actor

    def get(self, scope: str) -> bool | None:
        data = self._docs.get(f"{KILL_SWITCHES}/{check_id(scope)}", timeout=self._timeout)
        if data is None:
            return None
        halted = data.get("halted")
        return halted if isinstance(halted, bool) else None  # malformed -> unknown -> halted

    def set(self, scope: str, halted: bool) -> None:
        doc: dict[str, Any] = {"halted": halted, "updated_by": self._actor}
        if self._now is not None:
            doc["updated_at"] = ensure_utc(self._now()).isoformat()
        self._docs.set(f"{KILL_SWITCHES}/{check_id(scope)}", doc, timeout=self._timeout)


def _budget_path(key: BudgetKey) -> str:
    agent, day, kind = key
    return f"{BUDGETS}/{check_id(agent)}__{day.isoformat()}__{kind.value}"


def _amounts(doc: dict[str, Any] | None) -> tuple[Decimal, Decimal]:
    if doc is None:
        return ZERO, ZERO
    return Decimal(str(doc["committed"])), Decimal(str(doc["reserved"]))


class FirestoreBudgetStore:
    """Every mutation is one transaction on one document, so concurrent reservers
    cannot overspend (the read of committed+reserved and the write are serialized)."""

    def __init__(self, docs: DocStore, *, timeout: float = 5.0) -> None:
        self._docs = docs
        self._timeout = timeout

    def _write(self, txn: Txn, key: BudgetKey, committed: Decimal, reserved: Decimal) -> None:
        agent, day, kind = key
        txn.set(
            _budget_path(key),
            {
                "agent": agent,
                "day": day.isoformat(),
                "kind": kind.value,
                "committed": str(committed),
                "reserved": str(reserved),
            },
        )

    def try_reserve(self, key: BudgetKey, amount: Decimal, cap: Decimal) -> bool:
        def fn(txn: Txn) -> bool:
            c, r = _amounts(txn.get(_budget_path(key)))
            if c + r + amount > cap:
                return False
            self._write(txn, key, c, r + amount)
            return True

        return self._docs.run_transaction(fn)

    def settle(self, key: BudgetKey, reserved: Decimal, actual: Decimal) -> None:
        def fn(txn: Txn) -> None:
            c, r = _amounts(txn.get(_budget_path(key)))
            self._write(txn, key, c + actual, r - reserved)

        self._docs.run_transaction(fn)

    def release(self, key: BudgetKey, reserved: Decimal) -> None:
        def fn(txn: Txn) -> None:
            c, r = _amounts(txn.get(_budget_path(key)))
            self._write(txn, key, c, r - reserved)

        self._docs.run_transaction(fn)

    def usage(self, key: BudgetKey) -> tuple[Decimal, Decimal]:
        return _amounts(self._docs.get(_budget_path(key), timeout=self._timeout))


def _req_path(request_id: str) -> str:
    return f"{REQUESTS}/{check_id(request_id)}"


def _dec_path(request_id: str) -> str:
    return f"{DECISIONS}/{check_id(request_id)}"


class FirestoreApprovalStore:
    """Requests live in the runtime database; decisions in the control database,
    which the orchestrator can only read, so it cannot approve its own requests."""

    def __init__(self, runtime: DocStore, control: DocStore, *, timeout: float = 5.0) -> None:
        self._rt = runtime
        self._ctl = control
        self._timeout = timeout

    def create_request(self, rec: RequestRecord) -> None:
        if not self._rt.create(
            _req_path(rec.id), rec.model_dump(mode="json"), timeout=self._timeout
        ):
            raise ApprovalError(f"duplicate request id {rec.id}")

    def get_request(self, request_id: str) -> RequestRecord | None:
        d = self._rt.get(_req_path(request_id), timeout=self._timeout)
        return None if d is None else RequestRecord.model_validate(d)

    def unconsumed_requests(self) -> list[RequestRecord]:
        docs = self._rt.query_eq(REQUESTS, "consumed_at", None, timeout=self._timeout)
        return [RequestRecord.model_validate(d) for d in docs]

    def get_decision(self, request_id: str) -> DecisionRecord | None:
        d = self._ctl.get(_dec_path(request_id), timeout=self._timeout)
        return None if d is None else DecisionRecord.model_validate(d)

    def create_decision(self, rec: DecisionRecord) -> bool:
        return self._ctl.create(
            _dec_path(rec.id), rec.model_dump(mode="json"), timeout=self._timeout
        )

    def mark_expiry_logged(self, request_id: str) -> bool:
        path = _req_path(request_id)

        def fn(txn: Txn) -> bool:
            d = txn.get(path)
            if d is None or d.get("expiry_logged"):
                return False
            txn.set(path, {**d, "expiry_logged": True})
            return True

        return self._rt.run_transaction(fn)

    def consume(
        self, request_id: str, *, agent_id: str, run_id: str | None, now: datetime
    ) -> ConsumeOutcome:
        path = _req_path(request_id)
        stamp = ensure_utc(now).isoformat()

        def fn(txn: Txn) -> ConsumeOutcome:
            d = txn.get(path)
            if d is None:
                return ConsumeOutcome.UNKNOWN
            rec = RequestRecord.model_validate(d)
            if rec.requested_by != agent_id:
                return ConsumeOutcome.NOT_REQUESTER
            if rec.consumed_at is not None:
                return ConsumeOutcome.ALREADY_CONSUMED
            txn.set(path, {**d, "consumed_at": stamp, "consumed_by_run": run_id})
            return ConsumeOutcome.CONSUMED

        return self._rt.run_transaction(fn)
