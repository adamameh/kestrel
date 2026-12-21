"""Firestore stores: fail-closed kill switches, atomic budgets and approval consume,
and decisions kept out of the runtime database. Forced interleavings use the fake's
``before_commit`` hook so the race actually happens (not left to the GIL)."""

from __future__ import annotations

import threading
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from tests.gcp.fakes import FakeDocStore

from kestrel_core.approvals import (
    ApprovalQueue,
    ApprovalStatus,
    ConsumeOutcome,
    DecisionRecord,
    Principal,
    PrincipalKind,
)
from kestrel_core.audit import InMemoryAuditLog
from kestrel_core.budgets import BudgetKind
from kestrel_core.clock import FakeClock
from kestrel_core.errors import ApprovalError, Halted
from kestrel_core.kill_switch import GLOBAL_SCOPE, ActionKind, KillSwitches
from kestrel_core.registry import Registry
from kestrel_gcp.stores import (
    FirestoreApprovalStore,
    FirestoreBudgetStore,
    FirestoreKillSwitchStore,
)

OWNER = Principal(id="owner", kind=PrincipalKind.HUMAN)
KEY = ("research-lead", date(2026, 12, 21), BudgetKind.TOOL_CALLS)


def race(n: int, docs: FakeDocStore, work: Callable[[int], object]) -> list[object]:
    """Run ``work`` in n threads; every first attempt reads before any commits."""
    barrier = threading.Barrier(n, timeout=5)
    first = threading.local()

    def hook() -> None:
        if not getattr(first, "done", False):
            first.done = True
            barrier.wait()

    docs.before_commit = hook
    results: list[object] = [None] * n

    def run(i: int) -> None:
        try:
            results[i] = work(i)
        except Exception as exc:  # noqa: BLE001 - returned to the test to assert on
            results[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    docs.before_commit = None
    return results


# ---------------------------------------------------------------- kill switches


def ks_with(docs: FakeDocStore, audit: InMemoryAuditLog) -> KillSwitches:
    return KillSwitches(FirestoreKillSwitchStore(docs, timeout=2.0), audit)


def test_missing_doc_is_halted(audit: InMemoryAuditLog) -> None:
    docs = FakeDocStore()
    assert ks_with(docs, audit).is_halted(None)


@pytest.mark.parametrize("value", ["false", 0, None, "no", [False]])
def test_malformed_flag_is_halted(audit: InMemoryAuditLog, value: object) -> None:
    docs = FakeDocStore()
    docs.raw_put(f"kill_switches/{GLOBAL_SCOPE}", {"halted": value})
    docs.raw_put("kill_switches/research", {"halted": False})
    assert ks_with(docs, audit).is_halted("research")


@pytest.mark.parametrize("err", [TimeoutError("deadline"), ConnectionError("down"), RuntimeError])
def test_error_or_timeout_is_halted(audit: InMemoryAuditLog, err: Exception) -> None:
    docs = FakeDocStore()
    docs.raw_put(f"kill_switches/{GLOBAL_SCOPE}", {"halted": False})
    docs.fail = err if isinstance(err, Exception) else RuntimeError("x")
    ks = ks_with(docs, audit)
    assert ks.is_halted(None)
    with pytest.raises(Halted):
        ks.guard(ActionKind.ENTRY, team=None, actor="executor")
    ks.guard(ActionKind.FLATTEN, team=None, actor="executor")  # never blocked


def test_reads_are_bounded_by_the_configured_timeout(audit: InMemoryAuditLog) -> None:
    docs = FakeDocStore()
    ks_with(docs, audit).is_halted("research")
    assert docs.timeouts_seen
    assert set(docs.timeouts_seen) == {2.0}


def test_explicit_false_runs(audit: InMemoryAuditLog) -> None:
    docs = FakeDocStore()
    for s in (GLOBAL_SCOPE, "research"):
        docs.raw_put(f"kill_switches/{s}", {"halted": False})
    assert not ks_with(docs, audit).is_halted("research")


def test_path_injection_in_scope_fails_closed(audit: InMemoryAuditLog) -> None:
    docs = FakeDocStore()
    docs.raw_put(f"kill_switches/{GLOBAL_SCOPE}", {"halted": False})
    docs.raw_put("kill_switches/x/y/research", {"halted": False})
    assert ks_with(docs, audit).is_halted("x/y/research")


def test_set_records_actor_and_time() -> None:
    docs = FakeDocStore()
    t = datetime(2026, 12, 21, 15, tzinfo=UTC)
    FirestoreKillSwitchStore(docs, now=lambda: t, actor="seed-script").set("research", True)
    assert docs.snapshot("kill_switches/research")[1] == {
        "halted": True,
        "updated_by": "seed-script",
        "updated_at": "2026-12-21T15:00:00+00:00",
    }


# ---------------------------------------------------------------- budgets


def test_forced_interleaving_reserve_cannot_overspend() -> None:
    docs = FakeDocStore()
    store = FirestoreBudgetStore(docs)
    results = race(2, docs, lambda _: store.try_reserve(KEY, Decimal(1), Decimal(1)))
    assert sorted(results, key=str) == [False, True]
    assert docs.conflicts >= 1  # the race really happened
    assert store.usage(KEY) == (Decimal(0), Decimal(1))


def test_forced_interleaving_settle_and_release_are_not_lost() -> None:
    docs = FakeDocStore()
    store = FirestoreBudgetStore(docs)
    for _ in range(2):
        assert store.try_reserve(KEY, Decimal(1), Decimal(5))

    def work(i: int) -> None:
        if i == 0:
            store.settle(KEY, Decimal(1), Decimal(1))
        else:
            store.release(KEY, Decimal(1))

    race(2, docs, work)
    assert docs.conflicts >= 1
    assert store.usage(KEY) == (Decimal(1), Decimal(0))


def test_decimals_are_exact() -> None:
    store = FirestoreBudgetStore(FakeDocStore())
    k = ("research-lead", date(2026, 12, 21), BudgetKind.LLM_USD)
    for _ in range(10):
        assert store.try_reserve(k, Decimal("0.1"), Decimal("1.0"))
    assert not store.try_reserve(k, Decimal("0.01"), Decimal("1.0"))
    assert store.usage(k) == (Decimal(0), Decimal("1.0"))


def test_contention_exhaustion_raises_not_reserves() -> None:
    docs = FakeDocStore(max_attempts=1)
    store = FirestoreBudgetStore(docs)
    results = race(2, docs, lambda _: store.try_reserve(KEY, Decimal(1), Decimal(5)))
    errors = [r for r in results if isinstance(r, Exception)]
    assert [str(e) for e in errors] == ["transaction contention: too many attempts"]
    assert True in results
    assert store.usage(KEY) == (Decimal(0), Decimal(1))  # the loser reserved nothing


# ---------------------------------------------------------------- approvals


@pytest.fixture
def dbs() -> tuple[FakeDocStore, FakeDocStore]:
    return FakeDocStore(), FakeDocStore()


@pytest.fixture
def q(
    registry: Registry,
    audit: InMemoryAuditLog,
    clock: FakeClock,
    dbs: tuple[FakeDocStore, FakeDocStore],
) -> ApprovalQueue:
    store = FirestoreApprovalStore(*dbs)
    return ApprovalQueue(registry, audit, clock, approvers=["owner"], store=store)


def submit(q: ApprovalQueue) -> str:
    return q.submit(
        requested_by="research-lead", action="publish_report", payload={"id": 7}, reason="r"
    ).id


def test_forced_interleaving_consume_runs_once(
    q: ApprovalQueue, dbs: tuple[FakeDocStore, FakeDocStore]
) -> None:
    rid = submit(q)
    q.decide(rid, approver=OWNER, approve=True)
    store = FirestoreApprovalStore(*dbs)
    now = datetime(2026, 12, 21, 16, tzinfo=UTC)
    results = race(
        2,
        dbs[0],
        lambda i: store.consume(rid, agent_id="research-lead", run_id=f"run-{i}", now=now),
    )
    assert sorted(map(str, results)) == ["already_consumed", "consumed"]
    assert dbs[0].conflicts >= 1
    assert q.get(rid).status is ApprovalStatus.CONSUMED


def test_forced_interleaving_queue_consume_one_winner(
    q: ApprovalQueue, dbs: tuple[FakeDocStore, FakeDocStore]
) -> None:
    rid = submit(q)
    q.decide(rid, approver=OWNER, approve=True)

    def work(i: int) -> str:
        try:
            q.consume(rid, agent_id="research-lead", run_id=f"run-{i}")
        except ApprovalError:
            return "refused"
        return "consumed"

    assert sorted(map(str, race(2, dbs[0], work))) == ["consumed", "refused"]


def test_decisions_live_only_in_the_control_db(
    q: ApprovalQueue, dbs: tuple[FakeDocStore, FakeDocStore]
) -> None:
    runtime, control = dbs
    rid = submit(q)
    q.decide(rid, approver=OWNER, approve=True)
    assert control.snapshot(f"approval_decisions/{rid}")[1] is not None
    req = runtime.snapshot(f"approval_requests/{rid}")[1]
    assert req is not None
    assert "decided_by" not in req
    assert "status" not in req
    assert runtime.snapshot(f"approval_decisions/{rid}")[1] is None


def test_runtime_cannot_self_approve_by_writing_its_own_db(
    q: ApprovalQueue, dbs: tuple[FakeDocStore, FakeDocStore]
) -> None:
    runtime, _ = dbs
    rid = submit(q)
    forged = DecisionRecord(
        id=rid, approve=True, decided_by="owner", decided_at=datetime(2026, 12, 21, tzinfo=UTC)
    )
    runtime.raw_put(f"approval_decisions/{rid}", forged.model_dump(mode="json"))
    assert q.get(rid).status is ApprovalStatus.PENDING
    with pytest.raises(ApprovalError):
        q.consume(rid, agent_id="research-lead")


def test_forged_status_field_on_request_fails_closed(
    q: ApprovalQueue, dbs: tuple[FakeDocStore, FakeDocStore]
) -> None:
    runtime, _ = dbs
    rid = submit(q)
    path = f"approval_requests/{rid}"
    doc = runtime.snapshot(path)[1]
    assert doc is not None
    runtime.raw_put(path, {**doc, "status": "approved"})
    with pytest.raises(ValueError, match="status"):
        q.get(rid)
    with pytest.raises(ValueError, match="status"):
        q.consume(rid, agent_id="research-lead")


def test_decision_is_create_only(dbs: tuple[FakeDocStore, FakeDocStore]) -> None:
    store = FirestoreApprovalStore(*dbs)
    t = datetime(2026, 12, 21, tzinfo=UTC)
    assert store.create_decision(
        DecisionRecord(id="a1", approve=False, decided_by="o", decided_at=t)
    )
    assert not store.create_decision(
        DecisionRecord(id="a1", approve=True, decided_by="o", decided_at=t)
    )
    d = store.get_decision("a1")
    assert d is not None
    assert d.approve is False


def test_consume_records_run_id(q: ApprovalQueue, dbs: tuple[FakeDocStore, FakeDocStore]) -> None:
    rid = submit(q)
    q.decide(rid, approver=OWNER, approve=True)
    q.consume(rid, agent_id="research-lead", run_id="run-42")
    doc = dbs[0].snapshot(f"approval_requests/{rid}")[1]
    assert doc is not None
    assert doc["consumed_by_run"] == "run-42"


def test_store_outage_refuses_everything(
    q: ApprovalQueue, dbs: tuple[FakeDocStore, FakeDocStore]
) -> None:
    rid = submit(q)
    q.decide(rid, approver=OWNER, approve=True)
    dbs[1].fail = ConnectionError("control db down")
    with pytest.raises(ConnectionError):
        q.consume(rid, agent_id="research-lead")
    dbs[1].fail = None
    assert q.get(rid).status is ApprovalStatus.APPROVED  # not consumed by a failed attempt


def test_unknown_consume_outcome_values() -> None:
    assert {o.value for o in ConsumeOutcome} == {
        "consumed",
        "unknown",
        "not_requester",
        "already_consumed",
    }
