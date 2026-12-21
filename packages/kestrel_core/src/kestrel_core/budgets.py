"""Per-agent daily budgets (LLM spend, tool calls, actions), enforced in code.

Flow: ``reserve`` before work (denied up front if it would exceed the cap), then
``settle`` with the actual amount, or ``release`` if the work did not happen.
Reservation is atomic in the store, so concurrent callers cannot overspend.

The budget day is the local date at a configurable boundary (default midnight
America/Toronto); timestamps stay UTC and only the day key is computed locally.
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Final, Protocol
from zoneinfo import ZoneInfo

from kestrel_core.audit import AuditLog
from kestrel_core.clock import Clock
from kestrel_core.domain_types import ensure_utc, require_decimal
from kestrel_core.errors import BudgetExceeded
from kestrel_core.registry import AgentSpec, Registry

__all__ = [
    "DEFAULT_BUDGET_TZ",
    "BudgetDayPolicy",
    "BudgetKind",
    "BudgetLedger",
    "BudgetStore",
    "InMemoryBudgetStore",
    "Reservation",
]


DEFAULT_BUDGET_TZ: Final = ZoneInfo("America/Toronto")


class BudgetKind(StrEnum):
    LLM_USD = "llm_usd"
    TOOL_CALLS = "tool_calls"
    ACTIONS = "actions"


@dataclass(frozen=True)
class BudgetDayPolicy:
    tz: ZoneInfo = DEFAULT_BUDGET_TZ
    reset_at: time = time(0, 0)

    def day_of(self, t: datetime) -> date:
        local = ensure_utc(t).astimezone(self.tz)
        if local.time() < self.reset_at:
            return local.date() - timedelta(days=1)
        return local.date()


BudgetKey = tuple[str, date, BudgetKind]


class BudgetStore(Protocol):
    def try_reserve(self, key: BudgetKey, amount: Decimal, cap: Decimal) -> bool:
        """Atomically reserve if committed + reserved + amount <= cap."""
        ...

    def settle(self, key: BudgetKey, reserved: Decimal, actual: Decimal) -> None: ...

    def release(self, key: BudgetKey, reserved: Decimal) -> None: ...

    def usage(self, key: BudgetKey) -> tuple[Decimal, Decimal]:
        """(committed, reserved)."""
        ...


class InMemoryBudgetStore:
    def __init__(self) -> None:
        self._committed: dict[BudgetKey, Decimal] = {}
        self._reserved: dict[BudgetKey, Decimal] = {}
        self._lock = threading.Lock()

    def try_reserve(self, key: BudgetKey, amount: Decimal, cap: Decimal) -> bool:
        with self._lock:
            c = self._committed.get(key, Decimal(0))
            r = self._reserved.get(key, Decimal(0))
            if c + r + amount > cap:
                return False
            self._reserved[key] = r + amount
            return True

    def settle(self, key: BudgetKey, reserved: Decimal, actual: Decimal) -> None:
        with self._lock:
            self._reserved[key] = self._reserved.get(key, Decimal(0)) - reserved
            self._committed[key] = self._committed.get(key, Decimal(0)) + actual

    def release(self, key: BudgetKey, reserved: Decimal) -> None:
        with self._lock:
            self._reserved[key] = self._reserved.get(key, Decimal(0)) - reserved

    def usage(self, key: BudgetKey) -> tuple[Decimal, Decimal]:
        with self._lock:
            return self._committed.get(key, Decimal(0)), self._reserved.get(key, Decimal(0))


@dataclass(frozen=True)
class Reservation:
    id: str
    agent: str
    day: date
    kind: BudgetKind
    amount: Decimal


def _cap(spec: AgentSpec, kind: BudgetKind) -> Decimal:
    b = spec.budget
    if kind is BudgetKind.LLM_USD:
        return b.llm_usd
    if kind is BudgetKind.TOOL_CALLS:
        return Decimal(b.tool_calls)
    return Decimal(b.actions)


class BudgetLedger:
    def __init__(
        self,
        registry: Registry,
        store: BudgetStore,
        clock: Clock,
        audit: AuditLog,
        policy: BudgetDayPolicy | None = None,
    ) -> None:
        self._registry = registry
        self._store = store
        self._clock = clock
        self._audit = audit
        self._policy = policy or BudgetDayPolicy()
        self._open: dict[str, Reservation] = {}
        self._lock = threading.Lock()

    def today(self) -> date:
        return self._policy.day_of(self._clock.now())

    def reserve(self, agent_id: str, kind: BudgetKind, amount: Decimal) -> Reservation:
        amount = require_decimal("amount", amount)
        if amount <= 0:
            raise ValueError("reservation amount must be > 0")
        spec = self._registry.agent(agent_id)  # unknown agent -> RegistryError
        day = self.today()
        cap = _cap(spec, kind)
        ok = self._store.try_reserve((agent_id, day, kind), amount, cap)
        self._audit.append(
            actor=agent_id,
            action="budget.reserve",
            inputs={"kind": kind.value, "amount": str(amount), "day": day.isoformat()},
            outcome="reserved" if ok else "denied:cap",
        )
        if not ok:
            raise BudgetExceeded(f"{agent_id} {kind.value} cap {cap} reached for {day}")
        res = Reservation(uuid.uuid4().hex, agent_id, day, kind, amount)
        with self._lock:
            self._open[res.id] = res
        return res

    def _take(self, res: Reservation) -> Reservation:
        with self._lock:
            stored = self._open.pop(res.id, None)
        if stored is None:
            raise ValueError("reservation already settled/released or unknown")
        return stored

    def settle(self, res: Reservation, actual: Decimal) -> None:
        """Record actual usage. Actual may exceed the reservation; it is recorded honestly
        and blocks further reservations once over the cap."""
        actual = require_decimal("actual", actual)
        if actual < 0:
            raise ValueError("actual must be >= 0")
        stored = self._take(res)
        self._store.settle((stored.agent, stored.day, stored.kind), stored.amount, actual)
        self._audit.append(
            actor=stored.agent,
            action="budget.settle",
            inputs={
                "kind": stored.kind.value,
                "reserved": str(stored.amount),
                "actual": str(actual),
                "day": stored.day.isoformat(),
            },
            outcome="overrun" if actual > stored.amount else "settled",
            cost_usd=actual if stored.kind is BudgetKind.LLM_USD else Decimal(0),
        )

    def release(self, res: Reservation) -> None:
        stored = self._take(res)
        self._store.release((stored.agent, stored.day, stored.kind), stored.amount)
        self._audit.append(
            actor=stored.agent,
            action="budget.release",
            inputs={"kind": stored.kind.value, "amount": str(stored.amount)},
            outcome="released",
        )

    def remaining(self, agent_id: str, kind: BudgetKind) -> Decimal:
        spec = self._registry.agent(agent_id)
        committed, reserved = self._store.usage((agent_id, self.today(), kind))
        return max(_cap(spec, kind) - committed - reserved, Decimal(0))
