"""Edge cases for Phase 4A: short-side mirrors, early closes, time exits, 5m lookahead,
PIT compounding, cost rounding at stress 3, and determinism across input ordering.

Synthetic data only (no lake, no network). All cost numbers are explicit test values.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from tests.backtester.helpers import (
    DAY1,
    DAY2,
    DAY3,
    bar,
    calendar,
    et,
    explicit_costs,
    flat_session,
    run,
    spec,
)
from tests.core.test_signals import RICH, drive, random_walk

from kestrel_backtester.costs import CostError, SymbolCosts, fees, market_fill
from kestrel_core.adjust import ActionKind, CorporateAction, pit_adjust
from kestrel_core.bars import Bar, resample
from kestrel_core.signals import SignalAction
from kestrel_core.trades import OrderSide

D = Decimal
AT_3 = {"entry": {"all_of": [{"left": {"kind": "minutes_since_open"}, "op": "ge",
                              "right": {"kind": "const", "value": 3}}]}}  # fmt: skip
BOUNDS = [(et(d, 9, 30), et(d, 10, 0)) for d in (DAY1, DAY2, DAY3)]
FIVE = {
    "bar_minutes": 5,
    "entry": {"all_of": [{"left": {"kind": "price"}, "op": "gt",
                          "right": {"kind": "rolling_high", "period": 1}}]},
    "stop": {"kind": "percent", "pct": "0.3"},
    "target": {"r_multiple": "1"},
    "max_entries_per_day": 5,
}  # fmt: skip


def at(i: int, d: date = DAY1) -> datetime:
    return et(d, 9, 30) + timedelta(minutes=i)


def with_bar(bars: list[Bar], i: int, *args: Any, **kw: Any) -> list[Bar]:
    out = list(bars)
    out[i] = bar(out[i].ts, *args, symbol=out[i].symbol, **kw)
    return out


def perturb(bars: list[Bar]) -> list[Bar]:
    """Rewrite prices, range and volume; OHLC stays consistent."""
    return [
        replace(b, open=b.open * 2, high=b.high * 3, low=b.low / 2,
                close=(b.high * 3 + b.low / 2) / 2, volume=b.volume + 77)
        for b in bars
    ]  # fmt: skip


# ------------------------------------------------------------------ short-side mirrors


def test_short_stop_touched_fills_at_stop_not_bar_high() -> None:
    # Short at 100, stop 101.00. Bar 6 opens below the stop and trades up through it.
    bars = with_bar(flat_session(DAY1), 6, 100, "101.5", 100, 100)
    [t] = run(spec(**AT_3, direction="short"), {"QQQ": bars}).trades
    assert (t.exit_reason, t.exit_fill_price, t.exit_ts) == ("stop", D(101), at(6))
    assert t.signal_exit_price == D(101)
    assert t.net_pnl == D(-1000)  # 1000 x (100 - 101), never the 101.5 high


def test_short_target_needs_trade_through_or_better_open() -> None:
    s = spec(**AT_3, direction="short", target={"r_multiple": "1"})  # target 99.00
    touch = with_bar(flat_session(DAY1), 6, 100, 100, 99, 100)  # low == target: no fill
    through = with_bar(touch, 7, 100, 100, "98.99", 100)
    [t] = run(s, {"QQQ": through}).trades
    assert (t.exit_reason, t.exit_ts, t.exit_fill_price) == ("target", at(7), D(99))
    better = with_bar(flat_session(DAY1), 7, 98, 98, 98, 98)  # opens below the target
    [g] = run(s, {"QQQ": better}).trades
    assert (g.exit_reason, g.exit_ts, g.exit_fill_price) == ("target", at(7), D(98))
    assert g.net_pnl == D(2000)


def test_short_entry_and_cover_slippage_round_against_us() -> None:
    """Sell fill rounds DOWN, buy-to-cover rounds UP (5 bps impact each side)."""
    bars = flat_session(DAY1, "100.37")
    res = run(spec(**AT_3, direction="short"), {"QQQ": bars}, costs=explicit_costs())
    [t] = res.trades
    assert t.entry_fill_price == D("100.31")  # 100.319815 floored (ceil would be 100.32)
    assert t.exit_fill_price == D("100.43")  # 100.420185 ceiled (floor would be 100.42)
    assert t.entry_slippage_bps > 0
    assert t.exit_slippage_bps is not None
    assert t.exit_slippage_bps > 0
    assert t.qty == 990  # 1000 risk / (101.38 - 100.37)
    # Sell entry: (1 + 1) bp on 99306.90 = 19.86138 -> 19.87; cover: 1 bp on 99425.70 -> 9.95.
    assert t.fees == D("19.87") + D("9.95")
    assert t.net_pnl == D("-118.80") - D("29.82")


# ------------------------------------------------------------------ early close


def test_early_close_moves_the_flatten_window() -> None:
    """Session closes 09:50 (early close), lead 5 min: flatten starts 09:45."""
    cal = calendar(close=time(9, 50))
    bars = flat_session(DAY1, minutes=20)  # 09:30 .. 09:49, fills the short session
    res = run(spec(**AT_3), {"QQQ": bars}, cal=cal)
    [t] = res.trades
    assert (t.exit_reason, t.exit_ts) == ("eod_flatten", at(15))  # decided 09:45, next open
    assert t.exit_ts < et(DAY1, 9, 50)
    assert not [e for e in res.events if e.kind in {"eod_forced_close", "exit_at_last_close"}]


def test_early_close_blocks_entries_in_its_flatten_window() -> None:
    late = {"entry": {"all_of": [{"left": {"kind": "minutes_since_open"}, "op": "ge",
                                  "right": {"kind": "const", "value": 15}}]}}  # fmt: skip
    cal = calendar(close=time(9, 50))
    res = run(spec(**late), {"QQQ": flat_session(DAY1, minutes=20)}, cal=cal)
    assert res.trades == ()
    assert res.counters.get("entry_blocked:in_flatten_window", 0) == 6  # bars ending 09:45..50
    # Same bars on a regular 10:00 session: bar ending 09:45 may enter.
    [t] = run(spec(**late), {"QQQ": flat_session(DAY1, minutes=20)}).trades
    assert t.entry_ts == at(15)


# ------------------------------------------------------------------ time exit


def test_max_bars_held_exits_at_next_open_as_time_exit() -> None:
    # Fill at bar 3 open; bars 3, 4, 5 complete -> held 3 at bar 5 end; exit at bar 6 open.
    bars = with_bar(flat_session(DAY1), 6, "100.4", c=100)
    [t] = run(spec(**AT_3, max_bars_held=3), {"QQQ": bars}).trades
    assert t.exit_reason == "time_exit"
    assert (t.exit_ts, t.exit_fill_price) == (at(6), D("100.4"))  # next open, not bar-5 close
    assert t.signal_exit_price == D(100)


# ------------------------------------------------------------------ 5m bars


@pytest.mark.parametrize("k", [33, 47, 62, 78])
def test_5m_later_1m_bars_cannot_change_decisions_up_to_bucket_end(k: int) -> None:
    s = spec(**FIVE)
    base = random_walk(5)
    cut_i = (k // 5 + 1) * 5  # first 1m bar after the 5m bucket that contains bar k
    changed = base[:cut_i] + perturb(base[cut_i:])
    ref5, got5 = resample(base, 5, BOUNDS), resample(changed, 5, BOUNDS)
    n = cut_i // 5
    assert got5[:n] == ref5[:n]
    assert got5[n] != ref5[n]  # the perturbation is real
    assert drive(s, got5)[:n] == drive(s, ref5)[:n]

    ref, got = run(s, {"QQQ": base}), run(s, {"QQQ": changed})
    cut = base[cut_i].ts
    assert [t for t in got.trades if t.exit_ts < cut] == [t for t in ref.trades if t.exit_ts < cut]
    assert [e for e in got.events if e.ts < cut] == [e for e in ref.events if e.ts < cut]


def test_5m_fixture_trades_so_the_lookahead_test_is_not_vacuous() -> None:
    s = spec(**FIVE)
    res = run(s, {"QQQ": random_walk(5)})
    assert [t for t in res.trades if t.exit_ts < at(5, DAY2)]  # before the k=33 cut
    sigs = drive(s, resample(random_walk(5), 5, BOUNDS))
    assert any(x.action is SignalAction.ENTER for x in sigs[:7])


def test_5m_bucket_missing_1m_bars_still_forms_a_bar_and_fills() -> None:
    s = spec(**{**AT_3, "bar_minutes": 5})
    bars = with_bar(flat_session(DAY1), 7, "100.3", c=100)
    del bars[5:7]  # 09:35 and 09:36 missing: the 09:35 bucket has 3 source bars
    [b] = [x for x in resample(bars, 5, BOUNDS[:1]) if x.ts == at(5)]
    assert (b.source_bars, b.open) == (3, D("100.3"))
    res = run(s, {"QQQ": bars})
    [t] = res.trades
    assert (t.entry_ts, t.entry_fill_price) == (at(5), D("100.3"))  # first available print
    assert not [e for e in res.events if e.kind == "entry_cancelled"]


# ------------------------------------------------------------------ PIT adjustment


def _three(c1: str, c2: str, c3: str, *, vol: int = 1000) -> list[Bar]:
    return [bar(et(DAY1, 9, 30), c1, volume=vol), bar(et(DAY2, 9, 30), c2, volume=vol),
            bar(et(DAY3, 9, 30), c3, volume=vol)]  # fmt: skip


def test_dividend_then_split_on_later_day_compound() -> None:
    acts = [CorporateAction("QQQ", DAY2, ActionKind.DIVIDEND, cash=D(1)),
            CorporateAction("QQQ", DAY3, ActionKind.SPLIT, ratio=D(2))]  # fmt: skip
    out = pit_adjust(_three("100", "99", "49.5"), acts, as_of=DAY3)
    # Dividend factor 1 - 1/100 (DAY1 close; the later split is not between it and DAY2).
    assert out[0].close == D(100) * D("0.99") * (1 / D(2))
    assert out[1].close == D(99) * (1 / D(2))
    assert out[2].close == D("49.5")
    assert [b.volume for b in out] == [2000, 2000, 1000]
    # As of DAY2 the DAY3 split does not exist yet.
    as2 = pit_adjust(_three("100", "99", "49.5")[:2], acts, as_of=DAY2)
    assert [b.close for b in as2] == [D(100) * D("0.99"), D(99)]


def test_split_then_dividend_on_later_day_compound() -> None:
    acts = [CorporateAction("QQQ", DAY2, ActionKind.SPLIT, ratio=D(2)),
            CorporateAction("QQQ", DAY3, ActionKind.DIVIDEND, cash=D("0.5"))]  # fmt: skip
    out = pit_adjust(_three("100", "50", "49.5"), acts, as_of=DAY3)
    f = 1 - D("0.5") / D(50)  # DAY2 close, already on the post-split basis
    assert out[0].close == D(100) * (1 / D(2)) * f
    assert out[1].close == D(50) * f
    assert [b.volume for b in out] == [2000, 1000, 1000]
    # No DAY2 bar in the window: the DAY1 close is restated across the split (P = 50).
    no_day2 = [b for b in _three("100", "50", "49.5") if b.day != DAY2]
    gap = pit_adjust(no_day2, acts, as_of=DAY3)
    assert gap[0].close == D(100) * (1 / D(2)) * f


@pytest.mark.parametrize(("vol", "want"), [(1000, 1500), (1001, 1502), (1003, 1504), (1, 2)])
def test_fractional_split_volume_rounds_to_int(vol: int, want: int) -> None:
    """3-for-2 split: volume x 1.5 rounded half-even (Decimal default context)."""
    bars = [bar(et(DAY1, 9, 30), "150", volume=vol), bar(et(DAY2, 9, 30), "100", volume=vol)]
    [b0, b1] = pit_adjust(bars, [CorporateAction("QQQ", DAY2, ActionKind.SPLIT,
                                                 ratio=D("1.5"))], as_of=DAY2)  # fmt: skip
    assert isinstance(b0.volume, int)
    assert b0.volume == want
    assert abs(b0.volume - D(vol) * D("1.5")) <= D("0.5")
    assert abs(b0.close - D(100)) < D("1e-20")
    assert b1 == bars[1]


# ------------------------------------------------------------------ cost rounding

C = SymbolCosts(commission_bps=D(1), half_spread_bps=D(2), slippage_bps=D(3), sell_fee_bps=D(1))


def test_market_fill_rounding_direction_at_stress_3() -> None:
    # 5 bps x 3 = 15 bps.
    assert market_fill(OrderSide.BUY, D("100.37"), C, stress=3, multiplier=D(1)) == D("100.53")
    assert market_fill(OrderSide.SELL, D("100.37"), C, stress=3, multiplier=D(1)) == D("100.21")
    # With a 2x stale multiplier: 30 bps.
    assert market_fill(OrderSide.BUY, D("100.37"), C, stress=3, multiplier=D(2)) == D("100.68")
    assert market_fill(OrderSide.SELL, D("100.37"), C, stress=3, multiplier=D(2)) == D("100.06")
    # Exact cents stay put.
    assert market_fill(OrderSide.BUY, D(100), C, stress=3, multiplier=D(1)) == D("100.15")


def test_fees_ceil_to_cent_at_stress_3() -> None:
    assert fees(OrderSide.BUY, D("100.53"), 7, C, stress=3) == D("0.22")  # 0.211113
    assert fees(OrderSide.SELL, D("100.21"), 7, C, stress=3) == D("0.43")  # 0.420882
    assert fees(OrderSide.BUY, D(100), 100, C, stress=1) == D("1.00")  # exact: no bump
    assert fees(OrderSide.BUY, D(1), 1, C, stress=1) == D("0.01")  # 0.0001 -> one cent
    with pytest.raises(CostError):
        fees(OrderSide.BUY, D(1), 1, C, stress=0)


def test_engine_at_stress_3_uses_adverse_rounding() -> None:
    bars = flat_session(DAY1, "100.37")
    [t] = run(spec(**AT_3), {"QQQ": bars}, costs=explicit_costs(), stress=3).trades
    assert (t.entry_fill_price, t.exit_fill_price) == (D("100.53"), D("100.21"))
    assert t.qty == 990  # 1000 / (100.37 - 99.36)
    # Buy 3 bp on 99524.70 = 29.85741 -> 29.86; sell 6 bp on 99207.90 = 59.52474 -> 59.53.
    assert t.fees == D("29.86") + D("59.53")


# ------------------------------------------------------------------ determinism


def test_result_independent_of_bars_dict_insertion_order() -> None:
    s = spec(**RICH, universe=["GLD", "QQQ"])
    qqq = random_walk(3)
    gld = [replace(b, symbol="GLD") for b in random_walk(9)]
    costs = explicit_costs(["GLD", "QQQ"])
    a = run(s, {"GLD": gld, "QQQ": qqq}, costs=costs)
    b = run(s, {"QQQ": qqq, "GLD": gld}, costs=costs)
    assert {t.symbol for t in a.trades} == {"GLD", "QQQ"}, "fixture must trade both"
    assert a.to_json() == b.to_json()
    assert a.stamp == b.stamp
