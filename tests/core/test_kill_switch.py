"""Kill switches halt entries/actions but NEVER block flatten or risk reduction."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from tests.gcp.fakes import FirestoreKillSwitchFake

from kestrel_core.audit import AuditEntry, InMemoryAuditLog
from kestrel_core.clock import FakeClock
from kestrel_core.errors import Halted
from kestrel_core.kill_switch import (
    GLOBAL_SCOPE,
    RISK_REDUCING,
    ActionKind,
    InMemoryKillSwitchStore,
    KillSwitches,
    KillSwitchStore,
    classify_order,
)

RUNNING = {GLOBAL_SCOPE: False, "research": False, "trading": False}
ADDS_RISK = [a for a in ActionKind if a not in RISK_REDUCING]


@pytest.fixture(params=["memory", "firestore"])
def store(request: pytest.FixtureRequest) -> InMemoryKillSwitchStore:
    """Every guarantee test runs against the in-memory and the Firestore store."""
    if request.param == "firestore":
        return FirestoreKillSwitchFake(dict(RUNNING))  # type: ignore[return-value]
    return InMemoryKillSwitchStore(dict(RUNNING))


@pytest.fixture
def ks(store: InMemoryKillSwitchStore, audit: InMemoryAuditLog) -> KillSwitches:
    return KillSwitches(store, audit)


def guarded(ks: KillSwitches, kind: ActionKind, team: str, effect: Callable[[], None]) -> None:
    ks.guard(kind, team=team, actor="executor")
    effect()


def test_running_allows_everything(ks: KillSwitches) -> None:
    for kind in ActionKind:
        ks.guard(kind, team="trading", actor="executor")


def test_global_halt_halts_every_team(ks: KillSwitches) -> None:
    ks.halt(GLOBAL_SCOPE, actor="owner", reason="test")
    assert ks.is_halted("research")
    assert ks.is_halted("trading")
    assert ks.is_halted(None)


def test_team_halt_only_halts_that_team(ks: KillSwitches) -> None:
    ks.halt("research", actor="owner", reason="test")
    assert ks.is_halted("research")
    assert not ks.is_halted("trading")
    assert not ks.is_halted(None)


@pytest.mark.parametrize("kind", ADDS_RISK)
def test_halted_entry_does_not_run(ks: KillSwitches, kind: ActionKind) -> None:
    ks.halt(GLOBAL_SCOPE, actor="owner", reason="test")
    ran: list[bool] = []
    with pytest.raises(Halted):
        guarded(ks, kind, "trading", lambda: ran.append(True))
    assert ran == []


def _halt_global(ks: KillSwitches, _s: InMemoryKillSwitchStore) -> None:
    ks.halt(GLOBAL_SCOPE, actor="owner", reason="t")


def _halt_team(ks: KillSwitches, _s: InMemoryKillSwitchStore) -> None:
    ks.halt("trading", actor="owner", reason="t")


def _store_down(_ks: KillSwitches, s: InMemoryKillSwitchStore) -> None:
    s.fail_reads = True


@pytest.mark.parametrize("make_halted", [_halt_global, _halt_team, _store_down])
@pytest.mark.parametrize("kind", sorted(RISK_REDUCING))
def test_flatten_and_risk_reduction_never_blocked(
    ks: KillSwitches,
    store: InMemoryKillSwitchStore,
    make_halted: Callable[[KillSwitches, InMemoryKillSwitchStore], None],
    kind: ActionKind,
) -> None:
    make_halted(ks, store)
    assert ks.is_halted("trading")
    ran: list[bool] = []
    guarded(ks, kind, "trading", lambda: ran.append(True))
    assert ran == [True]


def test_flatten_allowed_even_if_audit_is_down(
    store: InMemoryKillSwitchStore, clock: FakeClock
) -> None:
    class BrokenAudit(InMemoryAuditLog):
        __slots__ = ()

        def append(self, **_kwargs: object) -> AuditEntry:
            raise OSError("audit down")

    ks = KillSwitches(store, BrokenAudit(clock))
    store.fail_reads = True
    ks.guard(ActionKind.FLATTEN, team="trading", actor="executor")  # must not raise


def test_store_error_fails_closed(ks: KillSwitches, store: InMemoryKillSwitchStore) -> None:
    store.fail_reads = True
    assert ks.is_halted("trading")
    with pytest.raises(Halted):
        ks.guard(ActionKind.ENTRY, team="trading", actor="executor")


@pytest.mark.parametrize("make_store", [InMemoryKillSwitchStore, FirestoreKillSwitchFake])
def test_missing_flag_fails_closed(
    audit: InMemoryAuditLog, make_store: Callable[..., KillSwitchStore]
) -> None:
    ks = KillSwitches(make_store({GLOBAL_SCOPE: False}), audit)
    assert ks.is_halted("opportunities")  # never configured
    assert KillSwitches(make_store(), audit).is_halted(None)


def test_resume_clears_halt(ks: KillSwitches) -> None:
    ks.halt("trading", actor="owner", reason="t")
    ks.resume("trading", actor="owner", reason="t")
    ks.guard(ActionKind.ENTRY, team="trading", actor="executor")


def test_guard_decisions_are_audited(ks: KillSwitches, audit: InMemoryAuditLog) -> None:
    ks.halt(GLOBAL_SCOPE, actor="owner", reason="drill")
    with pytest.raises(Halted):
        ks.guard(ActionKind.ENTRY, team="trading", actor="executor")
    ks.guard(ActionKind.FLATTEN, team="trading", actor="executor")
    outcomes = [(e.action, e.outcome) for e in audit.entries()]
    assert outcomes == [
        ("kill_switch.halt", "set"),
        ("kill_switch.guard", "blocked:halted"),
        ("kill_switch.guard", "allowed:risk_reducing"),
    ]


@pytest.mark.parametrize(
    ("position", "order", "expected"),
    [
        (0, 10, ActionKind.ENTRY),
        (0, -10, ActionKind.ENTRY),  # opening a short
        (100, 50, ActionKind.ENTRY),  # adding to a long
        (-100, -50, ActionKind.ENTRY),  # adding to a short
        (100, -100, ActionKind.FLATTEN),
        (-100, 100, ActionKind.FLATTEN),
        (100, -40, ActionKind.REDUCE_RISK),
        (-100, 40, ActionKind.REDUCE_RISK),
        (100, -150, ActionKind.ENTRY),  # flip through zero opens new risk
        (-100, 150, ActionKind.ENTRY),
    ],
)
def test_classify_order(position: int, order: int, expected: ActionKind) -> None:
    assert classify_order(position, order) is expected


def test_classify_zero_order_rejected() -> None:
    with pytest.raises(ValueError, match="non-zero"):
        classify_order(10, 0)


def test_flip_is_blocked_while_halted(ks: KillSwitches) -> None:
    ks.halt(GLOBAL_SCOPE, actor="owner", reason="t")
    with pytest.raises(Halted):
        ks.guard(classify_order(100, -150), team="trading", actor="executor")
    ks.guard(classify_order(100, -100), team="trading", actor="executor")
