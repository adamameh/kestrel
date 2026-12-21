"""M2: catalyst flags, scorecard math (hand-computed), promotion eligibility, EOD digest."""

from __future__ import annotations

import threading
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError
from tests.alerts.helpers import T_OPEN, calendar_2026

from kestrel_alerts.catalyst import CatalystChecker, DailyCallBudget, FixtureEarningsProvider
from kestrel_alerts.digest import digest_deliverable, digest_due, render_digest
from kestrel_alerts.promotion import GateEvidence, PromotionThresholds, evaluate
from kestrel_alerts.schema import CatalystStatus
from kestrel_alerts.scorecard import PaperTrade, compute_scorecard
from kestrel_core.clock import FakeClock
from kestrel_core.domain_types import Direction
from kestrel_core.market_calendar import MarketCalendar

D = Decimal

# ------------------------------------------------------------------ catalyst


def _checker(
    events: dict[str, list[datetime]] | None = None, *, cap: int = 100, timeout: float = 1.0
) -> tuple[CatalystChecker, FakeClock]:
    clock = FakeClock(T_OPEN)
    prov = FixtureEarningsProvider(events or {}) if events is not None else None
    return CatalystChecker(prov, DailyCallBudget(cap, clock), timeout_s=timeout), clock


def test_earnings_within_48h_flagged() -> None:
    t = T_OPEN + timedelta(hours=30)
    c, _ = _checker({"QQQ": [t]})
    f = c.check("QQQ", T_OPEN)
    assert f.status is CatalystStatus.OK
    assert f.earnings_within_48h is True
    assert f.earnings_at == t


def test_earnings_after_48h_not_flagged() -> None:
    c, _ = _checker({"QQQ": [T_OPEN + timedelta(hours=49)]})
    f = c.check("QQQ", T_OPEN)
    assert f.earnings_within_48h is False
    assert f.earnings_at is None


def test_past_earnings_ignored_and_unknown_symbol_ok() -> None:
    c, _ = _checker({"QQQ": [T_OPEN - timedelta(hours=1)]})
    assert c.check("QQQ", T_OPEN).earnings_within_48h is False
    assert c.check("XLE", T_OPEN).earnings_within_48h is False


def test_no_provider_is_unavailable() -> None:
    c, _ = _checker(None)
    f = c.check("QQQ", T_OPEN)
    assert f.status is CatalystStatus.UNAVAILABLE
    assert f.reason == "no_provider"


def test_timeout_returns_quickly_as_unavailable() -> None:
    release = threading.Event()

    class Slow:
        def next_earnings(self, symbol: str, after: datetime) -> datetime | None:  # noqa: ARG002
            release.wait(5)
            return None

    clock = FakeClock(T_OPEN)
    c = CatalystChecker(Slow(), DailyCallBudget(10, clock), timeout_s=0.05)
    f = c.check("QQQ", T_OPEN)
    release.set()
    c.close()
    assert f.status is CatalystStatus.UNAVAILABLE
    assert f.reason == "timeout"


def test_provider_error_is_unavailable() -> None:
    class Broken:
        def next_earnings(self, symbol: str, after: datetime) -> datetime | None:
            raise RuntimeError(f"boom {symbol} {after}")

    c = CatalystChecker(Broken(), DailyCallBudget(10, FakeClock(T_OPEN)))
    f = c.check("QQQ", T_OPEN)
    assert f.reason == "error:RuntimeError"


def test_budget_cap_then_reset_next_exchange_day() -> None:
    c, clock = _checker({"QQQ": []}, cap=1)
    assert c.check("QQQ", T_OPEN).status is CatalystStatus.OK
    assert c.check("QQQ", T_OPEN).reason == "budget_cap"
    clock.advance(timedelta(days=1))
    assert c.check("QQQ", clock.now()).status is CatalystStatus.OK


def test_naive_now_is_unavailable_not_raised() -> None:
    c, _ = _checker({"QQQ": []})
    assert c.check("QQQ", datetime(2026, 12, 21)).status is CatalystStatus.UNAVAILABLE  # noqa: DTZ001


# ------------------------------------------------------------------ scorecard

T = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)


def _trade(i: int, **kw: object) -> PaperTrade:
    data: dict[str, object] = {
        "trade_id": f"t{i}",
        "strategy_id": "fixture-orb",
        "symbol": "QQQ",
        "direction": Direction.LONG,
        "entry_ts": T + timedelta(days=i),
        "exit_ts": T + timedelta(days=i, hours=2),
    }
    data.update(kw)
    return PaperTrade.model_validate(data)


TRADES = [
    _trade(1, qty=100, signal_entry_price=D("100.00"), entry_fill_price=D("100.05"),
           exit_fill_price=D("102.05"), signal_exit_price=D("102.10"), fees=D(1)),   # +199
    _trade(2, qty=100, signal_entry_price=D("100.00"), entry_fill_price=D("100.00"),
           exit_fill_price=D("99.00"), fees=D(1)),                                     # -101
    _trade(3, direction=Direction.SHORT, qty=50, signal_entry_price=D("200.00"),
           entry_fill_price=D("199.90"), exit_fill_price=D("196.90")),                 # +150
    _trade(4, qty=100, signal_entry_price=D("50.00"), entry_fill_price=D("50.01"),
           exit_fill_price=D("49.01")),                                                # -100
]  # fmt: skip


def test_scorecard_matches_hand_computed() -> None:
    s = compute_scorecard("fixture-orb", list(reversed(TRADES)), starting_equity=D(100000))
    assert [t.net_pnl for t in TRADES] == [D(199), D(-101), D(150), D(-100)]
    assert (s.trades, s.wins, s.losses) == (4, 2, 2)
    assert s.win_rate == D("0.5000")
    assert s.profit_factor == D("1.74")  # 349 / 201
    assert s.expectancy == D("37.00")
    assert s.net_pnl == D("148.00")
    assert s.max_drawdown == D("101.00")  # 100199 -> 100098
    assert s.max_drawdown_pct == D("0.10")  # 101 / 100199
    assert s.avg_entry_slippage_bps == D("3.00")  # (5 + 0 + 5 + 2) / 4
    assert s.avg_exit_slippage_bps == D("4.90")  # (102.10 - 102.05) / 102.10
    assert s.first_trade == TRADES[0].entry_ts
    assert s.last_trade == TRADES[-1].exit_ts


def test_scorecard_empty_is_all_na() -> None:
    s = compute_scorecard("fixture-orb", [], starting_equity=D(100000))
    assert s.trades == 0
    assert s.win_rate is s.profit_factor is s.expectancy is s.max_drawdown is None
    assert s.max_drawdown_pct is s.avg_entry_slippage_bps is s.avg_exit_slippage_bps is None
    assert s.net_pnl == 0


def test_no_losses_profit_factor_na_and_zero_drawdown() -> None:
    s = compute_scorecard("fixture-orb", [TRADES[0], TRADES[2]])
    assert s.profit_factor is None
    assert s.max_drawdown == D("0.00")
    assert s.max_drawdown_pct is None  # no starting equity


def test_scorecard_rejects_mixed_strategies_and_duplicates() -> None:
    with pytest.raises(ValueError, match="another strategy"):
        compute_scorecard("other", TRADES)
    with pytest.raises(ValueError, match="duplicate"):
        compute_scorecard("fixture-orb", [TRADES[0], TRADES[0]])


def test_trade_exit_before_entry_rejected() -> None:
    with pytest.raises(ValidationError):
        _trade(9, qty=1, signal_entry_price=D(1), entry_fill_price=D(1), exit_fill_price=D(1),
               exit_ts=T)  # fmt: skip


# ------------------------------------------------------------------ promotion

CARD = compute_scorecard("fixture-orb", TRADES, starting_equity=D(100000))
OK_T = PromotionThresholds(min_shadow_days=60, min_trades=4, max_drawdown_pct=D(5))
OK_E = GateEvidence(strategy_id="fixture-orb", harness_passed=True, shadow_start=date(2026, 10, 1))


def test_default_thresholds_never_eligible() -> None:
    e = evaluate(CARD, OK_E, PromotionThresholds(), as_of=date(2026, 12, 21))
    assert not e.eligible
    assert {c.name for c in e.failing} == {"shadow_days", "min_trades", "max_drawdown"}
    assert all(c.detail == "threshold not set" for c in e.failing)


def test_no_gate_record_or_not_passed_never_eligible() -> None:
    assert not evaluate(CARD, None, OK_T, as_of=date(2026, 12, 21)).eligible
    failed = OK_E.model_copy(update={"harness_passed": False})
    e = evaluate(CARD, failed, OK_T, as_of=date(2026, 12, 21))
    assert [c.name for c in e.failing] == ["harness"]


def test_all_checks_pass_is_eligible() -> None:
    e = evaluate(CARD, OK_E, OK_T, as_of=date(2026, 12, 21))
    assert e.eligible, e.failing


def test_shadow_boundary() -> None:
    start = date(2026, 10, 1)
    assert not evaluate(CARD, OK_E, OK_T, as_of=start + timedelta(days=59)).eligible
    assert evaluate(CARD, OK_E, OK_T, as_of=start + timedelta(days=60)).eligible


def test_negative_expectancy_and_drawdown_limit_fail() -> None:
    losing = compute_scorecard("fixture-orb", [TRADES[1], TRADES[3]], starting_equity=D(1000))
    e = evaluate(losing, OK_E, OK_T.model_copy(update={"min_trades": 1}), as_of=date(2026, 12, 21))
    assert {c.name for c in e.failing} == {"expectancy", "max_drawdown"}


def test_trades_before_shadow_start_not_eligible() -> None:
    late = OK_E.model_copy(update={"shadow_start": date(2026, 12, 3)})  # TRADES start Dec 2
    e = evaluate(
        CARD, late, OK_T.model_copy(update={"min_shadow_days": 60}), as_of=date(2027, 3, 1)
    )
    assert [c.name for c in e.failing] == ["shadow_trades_only"]


def test_threshold_bounds() -> None:
    with pytest.raises(ValidationError):
        PromotionThresholds(min_shadow_days=30)
    with pytest.raises(ValidationError):
        PromotionThresholds(min_shadow_days=91)
    with pytest.raises(ValidationError):
        PromotionThresholds(extra=1)  # type: ignore[call-arg]


# ------------------------------------------------------------------ digest


@pytest.fixture
def cal() -> MarketCalendar:
    return calendar_2026()


def test_digest_due_after_close_only(cal: MarketCalendar) -> None:
    close = datetime(2026, 12, 21, 21, 0, tzinfo=UTC)  # 16:00 EST
    assert digest_due(cal, close - timedelta(seconds=1), None) is None
    assert digest_due(cal, close, None) == date(2026, 12, 21)
    assert digest_due(cal, close, date(2026, 12, 21)) is None  # already sent


def test_digest_due_early_close_and_holiday(cal: MarketCalendar) -> None:
    assert digest_due(cal, datetime(2026, 12, 24, 18, 1, tzinfo=UTC), None) == date(2026, 12, 24)
    assert digest_due(cal, datetime(2026, 12, 25, 22, 0, tzinfo=UTC), None) is None


def test_digest_due_calendar_error_is_not_due() -> None:
    class Broken(MarketCalendar):
        def __init__(self) -> None:
            pass

        def session_on(self, day: date) -> None:  # noqa: ARG002
            raise RuntimeError("no data")

    assert digest_due(Broken(), datetime(2026, 12, 21, 22, 0, tzinfo=UTC), None) is None


def test_digest_render() -> None:
    now = datetime(2026, 12, 21, 21, 5, tzinfo=UTC)
    e = evaluate(CARD, OK_E, PromotionThresholds(), as_of=date(2026, 12, 21))
    empty = compute_scorecard("fixture-b", [])
    e2 = evaluate(empty, None, PromotionThresholds(), as_of=date(2026, 12, 21))
    lines = render_digest(date(2026, 12, 21), [(CARD, e), (empty, e2)], now)
    text = "\n".join(lines)
    assert lines[0] == "Kestrel paper digest for 2026-12-21 (generated 2026-12-21 16:05:00 EST)"
    assert "fixture-orb: 4 trades | win 50.0% | PF 1.74 | exp $37.00 | net $148.00" in text
    assert "max DD $101.00 (0.10%) | slippage entry 3.00 bps, exit 4.90 bps" in text
    assert "promotion: not eligible; failing: shadow_days (threshold not set)" in text
    assert "fixture-b: 0 trades | win n/a | PF n/a | exp n/a | net $0.00" in text
    d = digest_deliverable(date(2026, 12, 21), [(CARD, e)], now)
    assert d.key == "digest:2026-12-21"
    assert "ELIGIBLE" not in d.payload["text"]


def test_digest_rejects_mismatched_rows() -> None:
    e = evaluate(CARD, OK_E, OK_T, as_of=date(2026, 12, 21))
    other = compute_scorecard("fixture-b", [])
    with pytest.raises(ValueError, match="do not match"):
        render_digest(date(2026, 12, 21), [(other, e)], T_OPEN)
