"""Dry run: render sample alerts and a digest from FIXTURE data. No network, no Slack,
no broker, no secrets. Prints to stdout only.

    uv run python scripts/alerts_dry_run.py

Every signal, trade and gate record below is made up to exercise the formatter.
None of it is a strategy result.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

from kestrel_alerts.builder import (
    AccountView,
    EntrySignal,
    ExitSignal,
    GateRecord,
    SizingPolicy,
    build_entry_alert,
    build_exit_alert,
    with_fill,
    with_submitted,
)
from kestrel_alerts.catalyst import CatalystChecker, DailyCallBudget, FixtureEarningsProvider
from kestrel_alerts.digest import render_digest
from kestrel_alerts.formatting import render_text
from kestrel_alerts.promotion import GateEvidence, PromotionThresholds, evaluate
from kestrel_alerts.schema import ExecMode, TradeAlert
from kestrel_alerts.scorecard import PaperTrade, compute_scorecard
from kestrel_core.audit import InMemoryAuditLog
from kestrel_core.clock import FakeClock
from kestrel_core.domain_types import Direction
from kestrel_core.kill_switch import InMemoryKillSwitchStore, KillSwitches
from kestrel_core.market_calendar import MarketCalendar, SessionSpec, StaticCalendarSource
from kestrel_core.risk import RiskBook, RiskBucketConfig

D = Decimal
NOW = datetime(2026, 12, 21, 15, 31, tzinfo=UTC)  # Mon 10:31 ET
SIGNAL_TS = NOW - timedelta(minutes=1)
EXIT_NOW = datetime(2026, 12, 21, 19, 12, tzinfo=UTC)  # 14:12 ET
EXIT_SIGNAL_TS = EXIT_NOW - timedelta(minutes=1)


_FIXTURE_SPEC = "f" * 64  # fixture spec hash, ONLY for the PAPER_FILLED format


class _FixtureGates:
    """Pretend governance record, ONLY to show the PAPER_FILLED format."""

    def get(self, strategy_id: str) -> GateRecord | None:
        return GateRecord(strategy_id=strategy_id, spec_hash=_FIXTURE_SPEC,
                          run_config_hash=_FIXTURE_SPEC,
                          harness_passed=True, paper_auto_enabled=True)  # fmt: skip


def _calendar() -> MarketCalendar:
    d0 = date(2026, 12, 21)
    specs = [SessionSpec(d0 + timedelta(i), time(9, 30), time(16, 0)) for i in range(4)]
    return MarketCalendar(StaticCalendarSource(d0, d0 + timedelta(3), specs), fetch_days=4)


def fixture_alerts() -> dict[str, TradeAlert]:
    """The sample alerts, keyed buy / blocked / filled / exit. Fixture data only."""
    clock = FakeClock(NOW)
    audit = InMemoryAuditLog(clock)
    ks = KillSwitches(InMemoryKillSwitchStore({"global": False, "trading": False}), audit)
    book = RiskBook(
        RiskBucketConfig(
            symbol_buckets={"QQQ": "us_equity", "XLE": "energy"},
            bucket_cap_fractions={"us_equity": D("0.02"), "energy": D("0.02")},
            portfolio_cap_fraction=D("0.04"),
        )
    )
    book.set_open_risk("XLE", D("2000"))  # energy bucket full -> BLOCKED example
    common = {
        "account": AccountView(equity=D(100000), buying_power=D(200000)),
        "policy": SizingPolicy(risk_fraction=D("0.005"), max_notional=D(50000)),
        "risk_book": book,
        "kill_switches": ks,
        "calendar": _calendar(),
        "clock": clock,
    }
    catalysts = CatalystChecker(FixtureEarningsProvider({}), DailyCallBudget(100, clock))
    buy_sig = EntrySignal(
        strategy_id="fixture-orb",
        symbol="QQQ",
        direction=Direction.LONG,
        signal_ts=SIGNAL_TS,
        entry_trigger="break above 10:00-10:30 range high",
        entry_price=D("520.00"),
        stop_price=D("517.50"),
        target_price=D("525.00"),
        exit_rule="target, stop, or 15:45 ET time exit",
        invalidation="close back inside the opening range",
        regime="trend_up",
    )
    buy = build_entry_alert(buy_sig, catalyst=catalysts.check("QQQ", NOW), **common)  # type: ignore[arg-type]
    blocked = build_entry_alert(
        buy_sig.model_copy(update={"symbol": "XLE", "entry_price": D("90.00"),
                                   "stop_price": D("89.00"), "target_price": D("92.00")}),
        **common,  # type: ignore[arg-type]
    )  # fmt: skip
    auto = build_entry_alert(
        buy_sig,
        requested_mode=ExecMode.PAPER_AUTO,
        gates=_FixtureGates(),
        spec_hash=_FIXTURE_SPEC,
        run_config_hash=_FIXTURE_SPEC,
        **common,  # type: ignore[arg-type]
    )
    filled = with_fill(with_submitted(auto, clock=clock), D("520.26"), clock=clock)
    clock.set(EXIT_NOW)  # the exit happens later in the session
    exit_ = build_exit_alert(
        ExitSignal(
            strategy_id="fixture-orb",
            symbol="QQQ",
            direction=Direction.LONG,
            shares=96,
            reason="target hit",
            signal_price=D("525.00"),
            signal_ts=EXIT_SIGNAL_TS,
            entry_fill_price=D("520.26"),
        ),
        clock=clock,
    )
    catalysts.close()
    return {"buy": buy, "blocked": blocked, "filled": filled, "exit": exit_}


def render() -> str:
    alerts = fixture_alerts()
    t0 = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
    trades = [
        PaperTrade(trade_id=f"t{i}", strategy_id="fixture-orb", symbol="QQQ",
                   direction=Direction.LONG, qty=100, signal_entry_price=D(100),
                   entry_fill_price=e, exit_fill_price=x, signal_exit_price=x,
                   entry_ts=t0 + timedelta(days=i), exit_ts=t0 + timedelta(days=i, hours=3),
                   fees=D(1))
        for i, (e, x) in enumerate([(D("100.05"), D("102.05")), (D(100), D(99)),
                                    (D("100.02"), D("101.50"))])
    ]  # fmt: skip
    card = compute_scorecard("fixture-orb", trades, starting_equity=D(100000))
    elig = evaluate(
        card,
        GateEvidence(strategy_id="fixture-orb", harness_passed=False),
        PromotionThresholds(),
        as_of=date(2026, 12, 21),
    )
    digest = render_digest(date(2026, 12, 21), [(card, elig)], NOW.replace(hour=21, minute=5))

    out = ["=== DRY RUN: fixture data only. Nothing sent, no orders, no secrets. ===", ""]
    for title, a in [
        ("BUY (ALERT_ONLY)", alerts["buy"]),
        ("BLOCKED (risk bucket)", alerts["blocked"]),
        ("PAPER_FILLED (format only; fixture gate record)", alerts["filled"]),
        ("EXIT", alerts["exit"]),
    ]:
        out += [f"--- {title} ---", *render_text(a), ""]
    out += ["--- EOD DIGEST ---", *digest]
    return "\n".join(out)


def main() -> int:
    print(render())  # noqa: T201 - CLI output
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
