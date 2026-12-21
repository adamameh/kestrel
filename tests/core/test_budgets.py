"""Budget enforcement: exact caps, reserve/settle/release, Toronto-day reset, concurrency."""

from __future__ import annotations

import threading
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from tests.gcp.fakes import FakeDocStore

from kestrel_core.audit import InMemoryAuditLog
from kestrel_core.budgets import (
    BudgetDayPolicy,
    BudgetKind,
    BudgetLedger,
    BudgetStore,
    InMemoryBudgetStore,
)
from kestrel_core.clock import FakeClock
from kestrel_core.errors import BudgetExceeded, RegistryError
from kestrel_core.registry import Registry
from kestrel_gcp.stores import FirestoreBudgetStore

D = Decimal
TORONTO = ZoneInfo("America/Toronto")


def make_store(kind: str) -> BudgetStore:
    return (
        FirestoreBudgetStore(FakeDocStore(max_attempts=200))
        if kind == "firestore"
        else InMemoryBudgetStore()
    )


@pytest.fixture(params=["memory", "firestore"])
def backend(request: pytest.FixtureRequest) -> str:
    """Every guarantee test runs against the in-memory and the Firestore store."""
    return str(request.param)


@pytest.fixture
def ledger(
    registry: Registry, clock: FakeClock, audit: InMemoryAuditLog, backend: str
) -> BudgetLedger:
    return BudgetLedger(registry, make_store(backend), clock, audit)


def test_reserve_up_to_cap_exactly(ledger: BudgetLedger) -> None:
    # research-lead: tool_calls cap 10
    for _ in range(10):
        ledger.reserve("research-lead", BudgetKind.TOOL_CALLS, D(1))
    assert ledger.remaining("research-lead", BudgetKind.TOOL_CALLS) == 0
    with pytest.raises(BudgetExceeded):
        ledger.reserve("research-lead", BudgetKind.TOOL_CALLS, D(1))


def test_reservation_that_would_exceed_is_denied_before_work(ledger: BudgetLedger) -> None:
    ledger.reserve("research-lead", BudgetKind.LLM_USD, D("4.99"))
    with pytest.raises(BudgetExceeded):
        ledger.reserve("research-lead", BudgetKind.LLM_USD, D("0.02"))
    ledger.reserve("research-lead", BudgetKind.LLM_USD, D("0.01"))  # exactly to 5.00


def test_zero_cap_denies_everything(ledger: BudgetLedger) -> None:
    with pytest.raises(BudgetExceeded):
        ledger.reserve("risk-monitor", BudgetKind.ACTIONS, D(1))


def test_settle_under_reservation_refunds(ledger: BudgetLedger) -> None:
    r = ledger.reserve("research-lead", BudgetKind.LLM_USD, D(3))
    ledger.settle(r, D("1.25"))
    assert ledger.remaining("research-lead", BudgetKind.LLM_USD) == D("3.75")


def test_overrun_is_recorded_and_blocks_further_spend(
    ledger: BudgetLedger, audit: InMemoryAuditLog
) -> None:
    r = ledger.reserve("research-lead", BudgetKind.LLM_USD, D(1))
    ledger.settle(r, D(6))  # provider charged more than estimated
    assert ledger.remaining("research-lead", BudgetKind.LLM_USD) == 0
    assert audit.entries()[-1].outcome == "overrun"
    assert audit.entries()[-1].cost_usd == D(6)
    with pytest.raises(BudgetExceeded):
        ledger.reserve("research-lead", BudgetKind.LLM_USD, D("0.01"))


def test_release_returns_capacity(ledger: BudgetLedger) -> None:
    r = ledger.reserve("research-sub", BudgetKind.ACTIONS, D(1))
    with pytest.raises(BudgetExceeded):
        ledger.reserve("research-sub", BudgetKind.ACTIONS, D(1))
    ledger.release(r)
    ledger.reserve("research-sub", BudgetKind.ACTIONS, D(1))


def test_double_settle_or_release_rejected(ledger: BudgetLedger) -> None:
    r = ledger.reserve("research-lead", BudgetKind.TOOL_CALLS, D(1))
    ledger.settle(r, D(1))
    with pytest.raises(ValueError, match="already"):
        ledger.settle(r, D(1))
    with pytest.raises(ValueError, match="already"):
        ledger.release(r)


@pytest.mark.parametrize("amount", [D(0), D(-1)])
def test_non_positive_reservation_rejected(ledger: BudgetLedger, amount: Decimal) -> None:
    with pytest.raises(ValueError, match="> 0"):
        ledger.reserve("research-lead", BudgetKind.TOOL_CALLS, amount)


def test_float_amount_rejected(ledger: BudgetLedger) -> None:
    with pytest.raises(TypeError):
        ledger.reserve("research-lead", BudgetKind.LLM_USD, 0.5)  # type: ignore[arg-type]


def test_unknown_agent_rejected(ledger: BudgetLedger) -> None:
    with pytest.raises(RegistryError):
        ledger.reserve("ghost", BudgetKind.TOOL_CALLS, D(1))


def test_budgets_are_per_agent(ledger: BudgetLedger) -> None:
    ledger.reserve("research-sub", BudgetKind.ACTIONS, D(1))
    ledger.reserve("research-lead", BudgetKind.ACTIONS, D(1))  # unaffected


# ------------------------------------------------------------------ day boundary
def toronto(y: int, m: int, d: int, hh: int, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=ZoneInfo("America/Toronto")).astimezone(UTC)


def test_resets_at_toronto_midnight_not_utc(registry: Registry, audit: InMemoryAuditLog) -> None:
    clock = FakeClock(toronto(2026, 12, 21, 18, 0))  # 23:00 UTC
    ledger = BudgetLedger(registry, InMemoryBudgetStore(), clock, audit)
    r = ledger.reserve("research-sub", BudgetKind.ACTIONS, D(1))
    ledger.settle(r, D(1))
    clock.set(toronto(2026, 12, 21, 20, 0))  # 01:00 UTC next day: still same Toronto day
    with pytest.raises(BudgetExceeded):
        ledger.reserve("research-sub", BudgetKind.ACTIONS, D(1))
    clock.set(toronto(2026, 12, 21, 23, 59))
    with pytest.raises(BudgetExceeded):
        ledger.reserve("research-sub", BudgetKind.ACTIONS, D(1))
    clock.set(toronto(2026, 12, 22, 0, 0))
    ledger.reserve("research-sub", BudgetKind.ACTIONS, D(1))


@pytest.mark.parametrize(
    ("local", "expected"),
    [
        # DST starts 2026-03-08 02:00 local; ends 2026-11-01 02:00 local.
        (datetime(2026, 3, 8, 0, 0, tzinfo=TORONTO), date(2026, 3, 8)),
        (datetime(2026, 3, 7, 23, 59, tzinfo=TORONTO), date(2026, 3, 7)),
        (datetime(2026, 11, 1, 0, 0, tzinfo=TORONTO), date(2026, 11, 1)),
        (datetime(2026, 10, 31, 23, 59, tzinfo=TORONTO), date(2026, 10, 31)),
    ],
)
def test_day_of_handles_dst(local: datetime, expected: date) -> None:
    t = local.astimezone(UTC)
    assert BudgetDayPolicy().day_of(t) == expected


def test_utc_offsets_differ_across_dst_for_toronto_midnight() -> None:
    p = BudgetDayPolicy()
    winter = datetime(2026, 1, 15, 5, 0, tzinfo=UTC)  # 00:00 EST
    summer = datetime(2026, 7, 15, 4, 0, tzinfo=UTC)  # 00:00 EDT
    assert p.day_of(winter) == date(2026, 1, 15)
    assert p.day_of(winter - timedelta(seconds=1)) == date(2026, 1, 14)
    assert p.day_of(summer) == date(2026, 7, 15)
    assert p.day_of(summer - timedelta(seconds=1)) == date(2026, 7, 14)


def test_boundary_is_configurable() -> None:
    p = BudgetDayPolicy(tz=ZoneInfo("UTC"), reset_at=time(6, 0))
    assert p.day_of(datetime(2026, 5, 2, 5, 59, tzinfo=UTC)) == date(2026, 5, 1)
    assert p.day_of(datetime(2026, 5, 2, 6, 0, tzinfo=UTC)) == date(2026, 5, 2)


def test_settle_after_rollover_charges_original_day(
    registry: Registry, audit: InMemoryAuditLog
) -> None:
    clock = FakeClock(toronto(2026, 12, 21, 23, 59))
    ledger = BudgetLedger(registry, InMemoryBudgetStore(), clock, audit)
    r = ledger.reserve("research-sub", BudgetKind.ACTIONS, D(1))
    clock.set(toronto(2026, 12, 22, 0, 1))
    ledger.settle(r, D(1))
    ledger.reserve("research-sub", BudgetKind.ACTIONS, D(1))  # new day is untouched


# ------------------------------------------------------------------ concurrency
def test_concurrent_reservations_cannot_overspend(
    registry: Registry, clock: FakeClock, audit: InMemoryAuditLog, backend: str
) -> None:
    ledger = BudgetLedger(registry, make_store(backend), clock, audit)
    ok: list[int] = []
    denied: list[int] = []
    barrier = threading.Barrier(40)

    def worker(i: int) -> None:
        barrier.wait()
        try:
            ledger.reserve("research-lead", BudgetKind.TOOL_CALLS, D(1))
            ok.append(i)
        except BudgetExceeded:
            denied.append(i)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(ok) == 10
    assert len(denied) == 30
    audit.verify_chain()
