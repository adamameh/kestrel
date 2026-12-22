"""Builder: sizing parity with kestrel_core, every BLOCKED rule, exec-mode gating."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from tests.alerts.helpers import T_SIGNAL, entry_signal, exit_signal

from kestrel_alerts.builder import (
    AccountView,
    EntrySignal,
    GateRecord,
    SizingPolicy,
    build_entry_alert,
    build_exit_alert,
    resolve_exec_mode,
    with_fill,
    with_submitted,
)
from kestrel_alerts.schema import AlertAction, BlockedRule, ExecMode, FillState, TradeAlert
from kestrel_core.audit import InMemoryAuditLog
from kestrel_core.clock import FakeClock
from kestrel_core.domain_types import Direction
from kestrel_core.kill_switch import InMemoryKillSwitchStore, KillSwitches
from kestrel_core.market_calendar import MarketCalendar
from kestrel_core.risk import RiskBook
from kestrel_core.sizing import SizingConstraints, size_position

Build = Callable[..., TradeAlert]


class Gates:
    def __init__(self, rec: GateRecord | None = None, *, fail: bool = False) -> None:
        self.rec, self.fail = rec, fail

    def get(self, strategy_id: str) -> GateRecord | None:  # noqa: ARG002
        if self.fail:
            raise ConnectionError("down")
        return self.rec


@pytest.fixture
def build(  # noqa: PLR0913, PLR0917 - pytest injects fixtures by name
    account: AccountView,
    policy: SizingPolicy,
    risk_book: RiskBook,
    kill_switches: KillSwitches,
    calendar: MarketCalendar,
    clock: FakeClock,
) -> Build:
    def _b(sig: EntrySignal | None = None, **kw: Any) -> TradeAlert:
        args: dict[str, Any] = {
            "account": account,
            "policy": policy,
            "risk_book": risk_book,
            "kill_switches": kill_switches,
            "calendar": calendar,
            "clock": clock,
        }
        args.update(kw)
        return build_entry_alert(sig or entry_signal(), **args)

    return _b


def test_buy_alert_sizes_with_core_sizing(
    build: Build, account: AccountView, policy: SizingPolicy
) -> None:
    a: TradeAlert = build()
    sig = entry_signal()
    ref = size_position(
        equity=account.equity,
        risk_fraction=policy.risk_fraction,
        entry=sig.entry_price,
        stop=sig.stop_price,
        direction=sig.direction,
        constraints=SizingConstraints(
            max_notional=policy.max_notional, buying_power=account.buying_power
        ),
    )
    assert a.action is AlertAction.BUY
    assert a.plan is not None
    assert a.plan.sizing is not None
    s = a.plan.sizing
    assert s.shares == ref.qty == 96  # min(500/2.5=200, 50000/520=96)
    assert s.binding == "max_notional"
    assert s.notional == Decimal("49920.00")
    assert s.pct_equity == Decimal("49.92")
    assert s.risk_amount == Decimal("240.00")
    assert a.plan.reward_risk == Decimal("2.00")
    assert a.exec_mode is ExecMode.ALERT_ONLY
    assert a.fill.state is FillState.NOT_SUBMITTED


def test_short_signal_is_sell(build: Build) -> None:
    sig = entry_signal(
        direction=Direction.SHORT,
        stop_price=Decimal("522.50"),
        target_price=Decimal("515.00"),
    )
    a = build(sig)
    assert a.action is AlertAction.SELL


def test_alert_id_is_deterministic(build: Build) -> None:
    assert build().alert_id == build().alert_id == "fixture-orb:qqq:20261221t153000z:buy"


def test_builder_never_mutates_risk_book(build: Build, risk_book: RiskBook) -> None:
    build()
    assert risk_book.total_open_risk() == 0


def _rule(a: TradeAlert) -> BlockedRule | None:
    assert a.action is AlertAction.BLOCKED
    assert a.fill.state is FillState.BLOCKED
    return a.fill.blocked_rule


@pytest.mark.parametrize("scope", ["global", "trading"])
def test_kill_switch_blocks(build: Build, ks_store: InMemoryKillSwitchStore, scope: str) -> None:
    ks_store.set(scope, True)
    assert _rule(build()) is BlockedRule.KILL_SWITCH


def test_unreadable_kill_switch_blocks(build: Build, ks_store: InMemoryKillSwitchStore) -> None:
    ks_store.fail_reads = True
    assert _rule(build()) is BlockedRule.KILL_SWITCH


def test_missing_kill_switch_flag_blocks(build: Build, audit: InMemoryAuditLog) -> None:
    ks = KillSwitches(InMemoryKillSwitchStore({}), audit)
    assert _rule(build(kill_switches=ks)) is BlockedRule.KILL_SWITCH


def test_market_closed_blocks(build: Build, clock: FakeClock) -> None:
    clock.set(datetime(2026, 12, 21, 21, 30, tzinfo=UTC))  # 16:30 ET
    a = build(entry_signal(signal_ts=datetime(2026, 12, 21, 21, 29, tzinfo=UTC)))
    assert _rule(a) is BlockedRule.MARKET_CLOSED


def test_holiday_blocks(build: Build, clock: FakeClock) -> None:
    clock.set(datetime(2026, 12, 25, 15, 31, tzinfo=UTC))
    a = build(entry_signal(signal_ts=datetime(2026, 12, 25, 15, 30, tzinfo=UTC)))
    assert _rule(a) is BlockedRule.MARKET_CLOSED


def test_calendar_error_blocks(build: Build) -> None:
    class Broken:
        def is_open(self, t: datetime) -> bool:  # noqa: ARG002
            raise RuntimeError("no data")

    a = build(calendar=Broken())
    assert _rule(a) is BlockedRule.MARKET_CLOSED


def test_no_calendar_blocks(build: Build) -> None:
    a = build(calendar=None)
    assert _rule(a) is BlockedRule.MARKET_CLOSED
    assert "no calendar" in (a.fill.blocked_detail or "")


def test_stale_signal_blocks(build: Build, clock: FakeClock) -> None:
    clock.advance(timedelta(minutes=5))
    a = build()
    assert _rule(a) is BlockedRule.STALE_SIGNAL
    assert a.fill.blocked_detail == "signal age 360s exceeds 120s"


def test_future_signal_is_a_bug(build: Build) -> None:
    with pytest.raises(ValueError, match="lookahead"):
        build(entry_signal(signal_ts=T_SIGNAL + timedelta(hours=1)))


def test_sizing_zero_blocks(build: Build) -> None:
    a = build(policy=SizingPolicy(risk_fraction=Decimal("0.005"), max_notional=Decimal("100")))
    assert _rule(a) is BlockedRule.SIZING_ZERO
    assert "max_notional" in (a.fill.blocked_detail or "")


def test_sizing_invalid_blocks(build: Build) -> None:
    a = build(policy=SizingPolicy(risk_fraction=Decimal("0.9")))
    assert _rule(a) is BlockedRule.SIZING_INVALID


def test_bucket_cap_rejects(build: Build, risk_book: RiskBook) -> None:
    risk_book.set_open_risk("QQQ", Decimal("2000"))  # bucket full (2% of 100k)
    assert _rule(build()) is BlockedRule.RISK_BUCKET_CAP


def test_portfolio_cap_rejects(build: Build, risk_book: RiskBook) -> None:
    risk_book.set_open_risk("XLE", Decimal("2000"))
    risk_book.set_open_risk("TLT", Decimal("2000"))  # portfolio full (4%)
    assert _rule(build()) is BlockedRule.RISK_PORTFOLIO_CAP


def test_unmapped_symbol_rejects(build: Build) -> None:
    assert _rule(build(entry_signal(symbol="GLD"))) is BlockedRule.RISK_UNMAPPED_SYMBOL


def test_risk_book_shrink_reduces_size(build: Build, risk_book: RiskBook) -> None:
    risk_book.set_open_risk("QQQ", Decimal("1900"))  # 100 room / 2.5 = 40 shares
    a = build()
    assert a.action is AlertAction.BUY
    assert a.plan
    assert a.plan.sizing
    assert a.plan.sizing.shares == 40
    assert a.plan.sizing.shrunk_by_risk_book


def test_rule_order_kill_switch_first(
    build: Build, ks_store: InMemoryKillSwitchStore, clock: FakeClock
) -> None:
    ks_store.set("global", True)
    clock.advance(timedelta(hours=1))  # also stale
    assert _rule(build()) is BlockedRule.KILL_SWITCH


# --------------------------------------------------------------- exec mode


SPEC = "a" * 64  # the running spec's hash (fixture)
RUN = "d" * 64  # the running run-config hash (fixture)


def _rec(sid: str = "fixture-orb", *, passed: bool = True, enabled: bool = True,
         spec: str = SPEC, run: str = RUN) -> GateRecord:  # fmt: skip
    return GateRecord(strategy_id=sid, spec_hash=spec, run_config_hash=run,
                      harness_passed=passed,
                      paper_auto_enabled=enabled)  # fmt: skip


def test_paper_auto_refused_without_harness_pass(build: Build) -> None:
    not_passed = Gates(_rec(passed=False))
    for gates in (None, Gates(None), Gates(fail=True), not_passed):
        a = build(
            requested_mode=ExecMode.PAPER_AUTO, gates=gates, spec_hash=SPEC, run_config_hash=RUN
        )
        assert a.exec_mode is ExecMode.ALERT_ONLY
        assert a.fill.state is FillState.NOT_SUBMITTED
        assert a.notes
        assert "PAPER_AUTO refused" in a.notes[0]


def test_paper_auto_refused_for_other_strategys_record() -> None:
    mode, _ = resolve_exec_mode(
        "fixture-orb",
        ExecMode.PAPER_AUTO,
        Gates(_rec("other")),
        SPEC,
        RUN,
    )
    assert mode is ExecMode.ALERT_ONLY


def test_gate_pass_alone_does_not_enable_paper_auto() -> None:
    """Phase 4D (owner): passing the gates starts the shadow clock; PAPER_AUTO also
    needs the owner's paper_auto_enable for the SAME spec hash, and the caller must
    run that spec with the same run config (equity, risk buckets, leverage, costs)."""
    cases = [
        (_rec(enabled=False), SPEC, RUN, "owner has not enabled"),
        (_rec(), "b" * 64, RUN, "running spec differs"),
        (_rec(), None, RUN, "running spec differs"),
        (_rec(spec="c" * 64), SPEC, RUN, "running spec differs"),
        (_rec(), SPEC, "e" * 64, "run config differs"),
        (_rec(), SPEC, None, "run config differs"),
        (_rec(run="f" * 64), SPEC, RUN, "run config differs"),
    ]
    for rec, running, run, why in cases:
        mode, note = resolve_exec_mode("fixture-orb", ExecMode.PAPER_AUTO, Gates(rec), running,
                                       run)  # fmt: skip
        assert mode is ExecMode.ALERT_ONLY
        assert note is not None
        assert why in note


def test_paper_auto_granted_after_harness_pass_then_fill(build: Build, clock: FakeClock) -> None:
    a = build(
        requested_mode=ExecMode.PAPER_AUTO,
        gates=Gates(_rec()),
        spec_hash=SPEC,
        run_config_hash=RUN,
    )
    assert a.exec_mode is ExecMode.PAPER_AUTO
    assert a.fill.state is FillState.PAPER_PENDING  # no order exists until executor acks
    with pytest.raises(ValueError, match="PAPER_SUBMITTED"):
        with_fill(a, Decimal("520.26"), clock=clock)
    sub = with_submitted(a, clock=clock)
    assert sub.fill.state is FillState.PAPER_SUBMITTED
    assert sub.alert_id == a.alert_id + ":submitted"
    filled = with_fill(sub, Decimal("520.26"), clock=clock)
    assert filled.alert_id == a.alert_id + ":submitted:filled"
    assert filled.fill.state is FillState.PAPER_FILLED
    assert filled.fill.slippage_bps == Decimal("5.00")


def test_with_submitted_refuses_alert_only(build: Build, clock: FakeClock) -> None:
    with pytest.raises(ValueError, match="PAPER_PENDING"):
        with_submitted(build(), clock=clock)


def test_with_fill_refuses_alert_only(build: Build, clock: FakeClock) -> None:
    with pytest.raises(ValueError, match="PAPER_SUBMITTED"):
        with_fill(build(), Decimal("520"), clock=clock)


def test_exit_never_blocked_even_when_halted(
    clock: FakeClock, ks_store: InMemoryKillSwitchStore
) -> None:
    ks_store.set("global", True)
    a = build_exit_alert(exit_signal(), clock=clock)
    assert a.action is AlertAction.EXIT
    assert a.exit
    assert a.exit.shares == 50
    assert a.fill.state is FillState.NOT_SUBMITTED


def test_exit_uses_its_own_time_not_the_entrys(clock: FakeClock) -> None:
    exit_sig_ts = datetime(2026, 12, 21, 19, 11, tzinfo=UTC)
    clock.set(datetime(2026, 12, 21, 19, 12, tzinfo=UTC))
    a = build_exit_alert(exit_signal(signal_ts=exit_sig_ts), clock=clock)
    assert a.ts == clock.now()
    assert a.alert_id == "fixture-orb:qqq:20261221t191100z:exit"


def test_exit_is_never_downgraded_by_the_gates(clock: FakeClock) -> None:
    """Reviewer (4D, rule 8): after a revocation or a run-config change, an open
    PAPER_AUTO position still gets its automatic exit; the gate result is noted."""
    for rec in (_rec(passed=False), _rec(run="f" * 64), None):
        a = build_exit_alert(exit_signal(), clock=clock, requested_mode=ExecMode.PAPER_AUTO,
                             gates=Gates(rec), spec_hash=SPEC,
                             run_config_hash=RUN)  # fmt: skip
        assert a.exec_mode is ExecMode.PAPER_AUTO
        assert a.fill.state is FillState.PAPER_PENDING
        assert a.notes
        assert "risk reduction" in a.notes[0]
    a = build_exit_alert(exit_signal(), clock=clock, gates=Gates(_rec()), spec_hash=SPEC,
                         run_config_hash=RUN)  # fmt: skip
    assert a.exec_mode is ExecMode.ALERT_ONLY  # never upgraded either
