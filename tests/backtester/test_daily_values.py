"""The backtester feeds daily model values point in time, and stamps how."""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from tests.backtester.helpers import calendar, risk, run, session_from_closes, spec, zero_costs

from kestrel_backtester.engine import BacktestConfig, BacktestResult, run_backtest
from kestrel_core.bars import Bar
from kestrel_core.strategy_spec import StrategySpec

DAYS = [d for d in (date(2024, 1, 2) + timedelta(i) for i in range(45)) if d.weekday() < 5]
LOWER = {"kind": "expected_range_lower", "multiple": 0.5}
RANGE = {"entry": {"all_of": [{"left": {"kind": "price"}, "op": "lt", "right": LOWER}]}}
CAL = calendar(DAYS)


def _bars(seed: int = 1) -> list[Bar]:
    r, p, out = random.Random(seed), 100.0, []
    for d in DAYS:
        closes = []
        for _ in range(30):
            p *= 1 + r.gauss(0, 0.002)
            closes.append(round(p, 2))
        out += session_from_closes(d, closes)
    return out


def test_no_trade_before_the_range_exists_then_trades() -> None:
    res = run(spec(**RANGE), {"QQQ": _bars()}, cal=CAL)
    assert res.trades
    assert min(t.entry_ts for t in res.trades).date() >= DAYS[21]


def test_later_days_never_change_earlier_trades() -> None:
    bars = _bars()
    cut = DAYS[28]
    crash = [b if b.day < cut else replace(b, open=b.open / 2, high=b.high / 2, low=b.low / 2,
                                           close=b.close / 2, vwap=None) for b in bars]  # fmt: skip
    a = run(spec(**RANGE), {"QQQ": bars}, cal=CAL)
    b = run(spec(**RANGE), {"QQQ": crash}, cal=CAL)
    early = [t for t in a.trades if t.entry_ts.date() < cut]
    assert early
    assert early == [t for t in b.trades if t.entry_ts.date() < cut]


def test_config_hash_changes_only_for_specs_that_use_them() -> None:
    plain = run(spec(), {"QQQ": _bars()}, cal=CAL)
    ranged = run(spec(**RANGE), {"QQQ": _bars()}, cal=CAL)
    assert plain.stamp.config_hash != ranged.stamp.config_hash


# ---------------------------------------------- holdout warm-up (owner, F45)
def _evaluate(
    s: StrategySpec, bars: list[Bar], warm: list[Bar], days: list[date] = DAYS
) -> BacktestResult:
    return run_backtest(
        s, bars_1m={"QQQ": bars}, actions=[], calendar=calendar(days), costs=zero_costs(),
        config=BacktestConfig(starting_equity=Decimal(100000), risk=risk()), stress=1,
        git_sha="t", warmup_1m={"QQQ": warm},
    )  # fmt: skip


SMA = {"entry": {"all_of": [{"left": {"kind": "price"}, "op": "lt",
                             "right": {"kind": "sma", "period": 60}}]}}  # fmt: skip


@pytest.mark.parametrize("over", [RANGE, SMA])
def test_warm_up_gives_the_same_signals_as_an_unbroken_run(over: dict[str, Any]) -> None:
    """Earlier bars fill the indicators and nothing else: no trade comes from them."""
    bars, cut = _bars(), DAYS[25]
    warm, held = [b for b in bars if b.day < cut], [b for b in bars if b.day >= cut]
    whole = run(spec(**over), {"QQQ": bars}, cal=CAL)
    want = [(t.entry_ts, t.exit_ts) for t in whole.trades if t.entry_ts.date() >= cut]
    got = _evaluate(spec(**over), held, warm)
    assert want
    assert [(t.entry_ts, t.exit_ts) for t in got.trades] == want
    cold = _evaluate(spec(**over), held, [])
    assert [(t.entry_ts, t.exit_ts) for t in cold.trades] != want
    assert cold.stamp.config_hash != got.stamp.config_hash


def test_warm_up_bars_from_the_evaluated_period_are_refused() -> None:
    bars, cut = _bars(), DAYS[25]
    held = [b for b in bars if b.day >= cut]
    with pytest.raises(ValueError, match="before the first evaluated"):
        _evaluate(spec(**SMA), held, [b for b in bars if b.day <= cut])


def test_warm_up_never_bridges_a_missing_session() -> None:
    bars, cut = _bars(), DAYS[25]
    held = [b for b in bars if b.day >= cut]
    gap = [b for b in bars if b.day < DAYS[24]]  # the session just before is missing
    a, b = _evaluate(spec(**SMA), held, gap), _evaluate(spec(**SMA), held, [])
    assert [t.entry_ts for t in a.trades] == [t.entry_ts for t in b.trades]


def test_garch_vol_trades_in_a_holdout_shorter_than_its_history() -> None:
    days = [d for d in (date(2022, 1, 3) + timedelta(i) for i in range(760)) if d.weekday() < 5]
    r, p, bars = random.Random(4), 100.0, []
    for d in days:
        closes = []
        for _ in range(30):
            p *= 1 + r.gauss(0, 0.002)
            closes.append(round(p, 2))
        bars += session_from_closes(d, closes)
    calm = {"entry": {"all_of": [{"left": {"kind": "garch_vol"}, "op": "lt",
                                  "right": {"kind": "const", "value": 0.5}}]}}  # fmt: skip
    cut = days[-12]
    warm, held = [b for b in bars if b.day < cut], [b for b in bars if b.day >= cut]
    assert _evaluate(spec(**calm), held, [], days).trades == ()
    got = _evaluate(spec(**calm), held, warm, days).trades
    assert min(t.entry_ts.date() for t in got) == cut
