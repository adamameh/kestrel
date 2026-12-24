"""F56: P01-P03, reports about a finished backtest. Never gates."""

from __future__ import annotations

import json
import random
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, cast, get_args

import pytest
from pydantic import BaseModel
from tests.backtester.helpers import bar
from tests.validation.helpers import World, register, registry
from tests.validation.synth import window_spec
from tests.validation.test_guards import VALIDATION, _files, _imports

from kestrel_core.domain_types import Direction
from kestrel_core.market_calendar import MarketCalendar, SessionSpec, StaticCalendarSource
from kestrel_core.signals import _make
from kestrel_core.strategy_spec import DAILY_KINDS, VOLUME_KINDS, Indicator, Sma, StrategySpec
from kestrel_core.trades import PaperTrade
from kestrel_validation.diagnostics import (
    by_time_of_day,
    diagnose,
    headline,
    per_trade,
    without_best,
)
from kestrel_validation.stats import compounded_return, sharpe

FULL, EARLY = date(2026, 12, 23), date(2026, 12, 24)
CAL = MarketCalendar(StaticCalendarSource(FULL, date(2026, 12, 25), [
    SessionSpec(day=FULL, open=time(9, 30), close=time(16, 0)),
    SessionSpec(day=EARLY, open=time(9, 30), close=time(13, 0)),
]))  # fmt: skip


def _trade(day: date, hhmm: str, pnl: str) -> PaperTrade:
    h, m = map(int, hhmm.split(":"))
    at = datetime(day.year, day.month, day.day, h, m, tzinfo=UTC) + timedelta(hours=5)  # New York
    return PaperTrade(
        trade_id=f"{day}-{hhmm}-{pnl}", strategy_id="strat-a", symbol="QQQ",
        direction=Direction.LONG, qty=1, signal_entry_price=Decimal(100),
        entry_fill_price=Decimal(100), entry_ts=at,
        exit_fill_price=Decimal(100) + Decimal(pnl), exit_ts=at + timedelta(minutes=1),
    )  # fmt: skip


def test_buckets_follow_the_session_calendar() -> None:
    want = {
        FULL: {"first_hour": ("9:30", "10:29"), "midday": ("10:30", "12:44"),
               "afternoon": ("12:45", "14:59"), "close": ("15:00", "15:59")},
        EARLY: {"first_hour": ("9:30", "10:29"), "midday": ("10:30", "11:14"),
                "afternoon": ("11:15", "11:59"), "close": ("12:00", "12:59")},
    }  # fmt: skip
    for day, edges in want.items():
        trades = [_trade(day, t, "1") for ts in edges.values() for t in ts]
        got = by_time_of_day(trades, CAL)
        assert [(b.name, b.stats.trades, b.net_pnl) for b in got] == [(n, 2, 2.0) for n in edges]


def test_a_trade_outside_the_session_is_an_error_not_a_bucket() -> None:
    for day, t in (
        (FULL, "9:29"),
        (FULL, "16:00"),
        (EARLY, "13:00"),
        (date(2026, 12, 25), "11:00"),
    ):
        with pytest.raises(ValueError, match="session"):
            by_time_of_day([_trade(day, t, "1")], CAL)


def test_a_high_win_rate_can_lose_money_and_the_report_says_so() -> None:
    p = per_trade([_trade(FULL, "10:00", "1")] * 9 + [_trade(FULL, "10:00", "-20")])
    assert (p.trades, p.win_rate, p.win_loss_ratio) == (10, 0.9, 0.05)
    assert p.expectancy == pytest.approx(-1.1)
    assert headline(p) == "win rate 90.0%, expectancy $-1.10 per trade, win/loss ratio 0.05"


def test_what_cannot_be_computed_is_not_zero() -> None:
    none = per_trade([])
    assert (none.win_rate, none.expectancy, none.win_loss_ratio) == (None, None, None)
    assert headline(none) == "win rate n/a, expectancy $n/a per trade, win/loss ratio n/a"
    even = per_trade([_trade(FULL, "10:00", "0"), _trade(FULL, "10:00", "2")])
    assert (even.win_rate, even.avg_loss, even.win_loss_ratio) == (0.5, None, None)
    assert [w.total_return for w in without_best([0.01] * 11)] == [
        None,
        pytest.approx(1.01**10 - 1),
    ]


def test_without_best_drops_exactly_the_best_sessions() -> None:
    rng = random.Random(1)
    base = [rng.gauss(0, 0.001) for _ in range(240)]
    days = [*base, *[0.05] * 10]
    rng.shuffle(days)
    ten, share = without_best(days)
    assert (ten.removed, share.removed) == (10, 3)  # 1% of 250, rounded up
    assert ten.total_return == pytest.approx(compounded_return(base))
    assert ten.sharpe == pytest.approx(sharpe(base))
    assert share.total_return == pytest.approx(compounded_return([*base, *[0.05] * 7]))


def test_the_report_adds_up_to_the_backtest() -> None:
    reg, _ = registry()
    register(reg)
    w = World(3, 30, drift=0.0005)
    o = w.trial(window_spec(20, 30))
    with pytest.raises(ValueError, match="not of this spec"):
        diagnose(window_spec(21, 30), o.result, o.returns, o.sessions, w.cal)
    before = reg.trial_count()
    d = diagnose(window_spec(20, 30), o.result, o.returns, o.sessions, w.cal)
    assert reg.trial_count() == before  # a report is not a trial
    gain = float(o.result.ending_equity - o.result.starting_equity)
    assert sum(b["net_pnl"] for b in d["by_entry_time"]) == pytest.approx(gain)
    assert sum(b["stats"]["trades"] for b in d["by_entry_time"]) == len(o.result.trades) > 0
    assert d["all_days"]["total_return"] == pytest.approx(
        float(o.result.ending_equity / o.result.starting_equity) - 1
    )
    assert json.loads(json.dumps(d, allow_nan=False)) == d
    assert d["window"] == {"first_day": str(o.sessions[0]), "last_day": str(o.sessions[-1])}
    with pytest.raises(ValueError, match="one session per return"):
        diagnose(window_spec(20, 30), o.result, o.returns, o.sessions[1:], w.cal)


def _uses(left: dict[str, object]) -> StrategySpec:
    rule = {"left": left, "op": "ge", "right": {"kind": "const", "value": 0}}
    return window_spec(20, 30, entry={"all_of": [rule]})


def test_a_volume_based_spec_is_flagged_and_still_allowed() -> None:
    assert window_spec(20, 30).not_live_comparable == ()
    assert _uses({"kind": "vwap_dist"}).not_live_comparable == ("vwap_dist",)
    rule = {"left": {"kind": "const", "value": 0}, "op": "ge", "right": {"kind": "vwap_dist"}}
    right = window_spec(20, 30, exit={"all_of": [rule]})
    assert right.not_live_comparable == ("vwap_dist",)  # either side, entry or exit
    reg, _ = registry()
    register(reg)
    spec, w = _uses({"kind": "vwap_dist"}), World(3, 12, drift=0.0)
    o = w.trial(spec)
    assert diagnose(spec, o.result, o.returns, o.sessions, w.cal)["not_live_comparable"] == [
        "vwap_dist"
    ]


def test_every_indicator_that_reads_volume_is_on_the_list() -> None:
    """By behaviour: the same prices with other volumes change exactly VOLUME_KINDS."""
    members = get_args(Indicator)
    if members and not isinstance(members[0], type):  # Annotated[A | B, ...]
        members = get_args(members[0])
    kinds = [k for k in members if k not in DAILY_KINDS]  # those see daily returns only
    assert set(VOLUME_KINDS) <= set(kinds)
    assert len(kinds) >= 10
    t0 = datetime(2024, 1, 2, 14, 30, tzinfo=UTC)
    rng = random.Random(1)
    px = [Decimal(rng.randrange(9700, 10300)) / 100 for _ in range(30)]

    def last(kind: type[BaseModel], volumes: list[int]) -> float | None:
        needs = {"period": 5} if "period" in kind.model_fields else {}
        feature = _make(cast("Any", kind(**needs)))
        if feature is None:
            return None  # a session clock
        for i, (p, v) in enumerate(zip(px, volumes, strict=True)):
            feature.update(bar(t0 + timedelta(minutes=i), p, p + 1, p - 1, p, volume=v))
        return feature.value()

    flat, uneven = [1000] * 30, [rng.randrange(1, 5000) for _ in range(30)]
    assert last(Sma, flat) is not None
    changed = {k for k in kinds if last(k, flat) != last(k, uneven)}
    assert changed == set(VOLUME_KINDS)


def test_no_module_that_judges_a_strategy_can_see_a_diagnostic() -> None:
    users = {p.name for p in _files() if "kestrel_validation.diagnostics" in _imports(p)}
    assert users == {"cli.py"}
    for name in ("gates", "gate_checks", "promotion", "harness", "robustness", "trials"):
        assert "diagnostics" not in (VALIDATION / f"{name}.py").read_text(), name
