"""Shared signal engine: completed bars only, point-in-time adjustment, replay parity."""

from __future__ import annotations

import random
from collections.abc import Sequence
from dataclasses import replace
from datetime import timedelta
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
    flat_session,
    risk,
    session_from_closes,
    spec,
)

from kestrel_core.adjust import ActionKind, CorporateAction
from kestrel_core.bars import Bar, BarError
from kestrel_core.domain_types import Direction
from kestrel_core.market_calendar import MarketCalendar
from kestrel_core.risk import RiskBook
from kestrel_core.signals import (
    ExitReason,
    PositionView,
    SessionInfo,
    Signal,
    SignalAction,
    SignalEngine,
    size_entry,
)
from kestrel_core.strategy_spec import StrategySpec

D = Decimal


def drive(
    s: StrategySpec,
    bars: Sequence[Bar],
    actions: Sequence[CorporateAction] = (),
    cal: MarketCalendar | None = None,
    position: PositionView | None = None,
) -> list[Signal]:
    cal = cal or calendar()
    eng = SignalEngine(s, bars[0].symbol, actions)
    out, day = [], None
    for b in bars:
        if b.day != day:
            day = b.day
            info = SessionInfo.from_calendar(cal, day)
            assert info is not None
            eng.start_session(info)
        out.append(eng.on_bar(b, position))
    return out


def random_walk(seed: int, days: Sequence[Any] = (DAY1, DAY2, DAY3)) -> list[Bar]:
    rng = random.Random(seed)  # noqa: S311 - deterministic fixture data
    out: list[Bar] = []
    px = 100.0
    for d in days:
        t0 = et(d, 9, 30)
        for i in range(30):
            o = px
            px = max(1.0, px + rng.uniform(-0.6, 0.6))
            hi = max(o, px) + rng.uniform(0, 0.3)
            lo = min(o, px) - rng.uniform(0, 0.3)
            out.append(bar(t0 + timedelta(minutes=i), round(o, 2), round(hi, 2), round(lo, 2),
                           round(px, 2), volume=rng.randint(0, 2000)))  # fmt: skip
    return out


RICH = {
    "entry": {"all_of": [
        {"left": {"kind": "ema", "period": 3}, "op": "crosses_above",
         "right": {"kind": "sma", "period": 8}},
        {"left": {"kind": "vwap_dist"}, "op": "gt", "right": {"kind": "const", "value": -1}},
        {"left": {"kind": "ret", "period": 2}, "op": "gt", "right": {"kind": "const", "value": -1}},
    ]},
    "stop": {"kind": "atr", "period": 5, "multiple": "1.5"},
    "target": {"r_multiple": "2"},
    "max_entries_per_day": 20,
}  # fmt: skip


# ------------------------------------------------------------------ lookahead


def test_rolling_high_excludes_the_current_bar() -> None:
    sigs = drive(spec(), session_from_closes(DAY1, [10, 11, 12, 13, 13]))
    assert [x.action for x in sigs[:3]] == [SignalAction.HOLD] * 3  # not warm (3 prior bars)
    assert sigs[3].action is SignalAction.ENTER  # 13 > max high of bars 0..2 (12)
    # Had bar t been included, 13 > 13 would be false. Bar 4: 13 > max(11,12,13) false.
    assert sigs[4].action is SignalAction.HOLD


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_future_bars_cannot_change_past_decisions(seed: int) -> None:
    s = spec(**RICH)
    base = random_walk(seed)
    ref = drive(s, base)
    assert any(x.action is SignalAction.ENTER for x in ref), "fixture must produce entries"
    for k in (5, 29, 30, 47, 75):
        # Rewrite every later bar (prices, range, volume); OHLC stays consistent.
        future = [
            replace(b, open=b.open * 2, high=b.high * 3, low=b.low / 2,
                    close=(b.high * 3 + b.low / 2) / 2, volume=b.volume + 77)
            for b in base[k + 1 :]
        ]  # fmt: skip
        got = drive(s, base[: k + 1] + future)
        assert got[: k + 1] == ref[: k + 1], f"decision at or before bar {k} changed"


def test_engine_rejects_out_of_session_and_unordered_bars() -> None:
    s = spec()
    eng = SignalEngine(s, "QQQ")
    b = flat_session(DAY1)
    with pytest.raises(BarError, match="start_session"):
        eng.on_bar(b[0], None)
    info = SessionInfo.from_calendar(calendar(), DAY1)
    assert info is not None
    eng.start_session(info)
    eng.on_bar(b[1], None)
    with pytest.raises(BarError, match="order"):
        eng.on_bar(b[0], None)
    with pytest.raises(BarError, match="outside"):
        eng.on_bar(bar(et(DAY1, 10, 0), 100), None)  # starts at the close
    with pytest.raises(BarError, match="QQQ engine"):
        eng.on_bar(bar(et(DAY1, 9, 40), 100, symbol="TLT"), None)
    with pytest.raises(BarError, match="5m bar"):
        eng.on_bar(bar(et(DAY1, 9, 45), 100, minutes=5), None)
    with pytest.raises(BarError, match="into or past"):
        eng.start_session(info)  # history already holds DAY1 bars
    with pytest.raises(ValueError, match="universe"):
        SignalEngine(s, "TLT")


# ------------------------------------------------------------------ PIT adjustment


def _div(d: Any, cash: str) -> CorporateAction:
    return CorporateAction("QQQ", d, ActionKind.DIVIDEND, cash=D(cash))


PIT_SPEC = {
    "entry": {"all_of": [{"left": {"kind": "price"}, "op": "gt",
                          "right": {"kind": "sma", "period": 20}}]},
    "max_entries_per_day": 20,
}  # fmt: skip


def test_signal_at_t_unchanged_when_a_later_dividend_is_added() -> None:
    """Owner's test: an action dated after t can never change the decision at t."""
    s = spec(**PIT_SPEC)
    bars = random_walk(7)
    t_index = 59  # last bar of DAY2
    without = drive(s, bars[: t_index + 1])
    with_later = drive(s, bars[: t_index + 1], actions=[_div(DAY3, "1.50")])
    assert with_later == without
    # And over the full stream: DAY1/DAY2 decisions identical, DAY3 may differ.
    full_a = drive(s, bars)
    full_b = drive(s, bars, actions=[_div(DAY3, "1.50")])
    assert full_a[:60] == full_b[:60]


def test_dividend_on_or_before_t_is_applied() -> None:
    """Sanity: the adjustment is real. DAY1 at 100, DAY2 at 97 after a 4.00 dividend."""
    s = spec(**PIT_SPEC)
    bars = flat_session(DAY1, 100) + flat_session(DAY2, 97)
    raw = drive(s, bars)
    adj = drive(s, bars, actions=[_div(DAY2, "4")])
    # Raw: SMA(20) = (19 x 100 + 97) / 20 = 99.85 > 97, so no entry early on DAY2.
    assert raw[30].action is SignalAction.HOLD
    # PIT: DAY1 restated to 96, SMA = 96.05 < 97, so the first DAY2 bar enters.
    assert adj[30].action is SignalAction.ENTER
    assert adj[:30] == raw[:30]  # DAY1 decisions are untouched by the DAY2 dividend


def test_split_on_session_day_restates_history_not_today() -> None:
    s = spec(**PIT_SPEC)
    bars = flat_session(DAY1, 200) + flat_session(DAY2, 101)
    sp = CorporateAction("QQQ", DAY2, ActionKind.SPLIT, ratio=D(2))
    sigs = drive(s, bars, actions=[sp])
    assert sigs[30].action is SignalAction.ENTER  # 101 > 100 (DAY1 halved)
    assert sigs[30].signal_price == D(101)  # orders use the raw price


# ------------------------------------------------------------------ replay parity


def test_fresh_engine_with_history_matches_continuous_engine() -> None:
    s = spec(**RICH)
    bars = random_walk(11)
    continuous = drive(s, bars)
    cal = calendar()
    fresh = SignalEngine(s, "QQQ")
    fresh.seed(bars[:60])
    info = SessionInfo.from_calendar(cal, DAY3)
    assert info is not None
    fresh.start_session(info)
    got = [fresh.on_bar(b, None) for b in bars[60:]]
    assert got == continuous[60:]


# ------------------------------------------------------------------ rules


def test_entry_windows_and_limits() -> None:
    always = {"entry": {"all_of": [{"left": {"kind": "price"}, "op": "gt",
                                    "right": {"kind": "const", "value": 0}}]}}  # fmt: skip
    sigs = drive(spec(**always, entry_start_minutes=3, entry_cutoff_minutes=10,
                      max_entries_per_day=2), flat_session(DAY1))  # fmt: skip
    notes = [x.note for x in sigs]
    assert notes[:2] == ["before_entry_start"] * 2  # bar ends 09:31, 09:32
    assert [x.action for x in sigs[2:4]] == [SignalAction.ENTER] * 2
    assert notes[4] == "max_entries_today"
    # Cutoff: bar ending 09:50 has 10 min to close -> blocked (limit checked first).
    lim = drive(spec(**always, entry_cutoff_minutes=10, max_entries_per_day=20),
                flat_session(DAY1))  # fmt: skip
    assert lim[18].action is SignalAction.ENTER  # ends 09:49, 11 min left
    assert lim[19].note == "after_entry_cutoff"
    # Flatten window (lead 5 min): bar ending 09:55 is blocked.
    full = drive(spec(**always, entry_start_minutes=10, max_entries_per_day=20),
                 flat_session(DAY1))  # fmt: skip
    assert full[23].action is SignalAction.ENTER
    assert full[24].note == "in_flatten_window"
    stale = flat_session(DAY1)
    stale[5] = replace(stale[5], volume=0)
    st = drive(spec(**always, max_entries_per_day=20), stale)
    assert st[5].note == "stale_signal_bar"


def test_exits_eod_rule_time() -> None:
    pos = PositionView(Direction.LONG, bars_held=1)
    s = spec(exit={"all_of": [{"left": {"kind": "minutes_since_open"}, "op": "ge",
                               "right": {"kind": "const", "value": 10}}]})  # fmt: skip
    sigs = drive(s, flat_session(DAY1), position=pos)
    assert sigs[8].action is SignalAction.HOLD
    assert (sigs[9].action, sigs[9].exit_reason) == (SignalAction.EXIT, ExitReason.RULE)
    assert sigs[24].exit_reason is ExitReason.EOD  # bar ends 09:55 = flatten start
    t = drive(spec(max_bars_held=3), flat_session(DAY1), position=PositionView(Direction.LONG, 3))
    assert t[0].exit_reason is ExitReason.TIME


def test_stop_and_target_prices_are_cents_rounded_conservatively() -> None:
    always = {"entry": {"all_of": [{"left": {"kind": "price"}, "op": "gt",
                                    "right": {"kind": "const", "value": 0}}]}}  # fmt: skip
    b = [bar(et(DAY1, 9, 30), "100.37")]
    [lng] = drive(spec(**always, target={"r_multiple": "2"}), b)
    assert lng.stop_price == D("99.36")  # 99.3663 floored (further from entry)
    assert lng.target_price == D("102.39")  # 100.37 + 2 x 1.01
    [sht] = drive(spec(**always, direction="short", target={"r_multiple": "2"}), b)
    assert sht.stop_price == D("101.38")  # 101.3737 ceiled
    assert sht.target_price == D("98.35")


def test_atr_stop_needs_warm_atr() -> None:
    always = {"entry": {"all_of": [{"left": {"kind": "price"}, "op": "gt",
                                    "right": {"kind": "const", "value": 0}}]}}  # fmt: skip
    s = spec(**always, stop={"kind": "atr", "period": 3, "multiple": "2"}, max_entries_per_day=5)
    sigs = drive(s, session_from_closes(DAY1, [10, 11, 10, 11, 10]))
    assert [x.note for x in sigs[:3]] == ["stop_undefined"] * 3
    assert sigs[3].action is SignalAction.ENTER
    assert sigs[3].stop_price == D(9)  # close 11 - 2 x mean TR(1, 1, 1)


def test_crossover_memory_resets_each_session() -> None:
    s = spec(entry={"all_of": [{"left": {"kind": "price"}, "op": "crosses_above",
                                "right": {"kind": "const", "value": 100}}]})  # fmt: skip
    bars = flat_session(DAY1, 99) + flat_session(DAY2, 101)
    sigs = drive(s, bars)
    assert sigs[30].action is SignalAction.HOLD  # no in-session previous value
    assert all(x.action is SignalAction.HOLD for x in sigs)


# ------------------------------------------------------------------ sizing


def test_size_entry_uses_core_sizing_and_risk_book() -> None:
    always = {"entry": {"all_of": [{"left": {"kind": "price"}, "op": "gt",
                                    "right": {"kind": "const", "value": 0}}]}}  # fmt: skip
    [sig] = drive(spec(**always), [bar(et(DAY1, 9, 30), 100)])
    book = RiskBook(risk())
    sz = size_entry(sig, equity=D(100000), risk_fraction=D("0.01"), risk_book=book)
    assert (sz.qty, sz.risk_per_share, sz.reason) == (1000, D(1), "approve")
    book.set_open_risk("QQQ", D(4900))
    shrunk = size_entry(sig, equity=D(100000), risk_fraction=D("0.01"), risk_book=book)
    assert (shrunk.qty, shrunk.reason) == (100, "shrink")
    unmapped = replace(sig, symbol="TLT")
    assert size_entry(unmapped, equity=D(100000), risk_fraction=D("0.01"),
                      risk_book=book).reason == "risk_unmapped_symbol"  # fmt: skip
    bad = replace(sig, stop_price=D(101))  # long stop above entry
    assert size_entry(bad, equity=D(100000), risk_fraction=D("0.01"),
                      risk_book=book).reason.startswith("sizing_invalid")  # fmt: skip
    with pytest.raises(ValueError, match="ENTER"):
        size_entry(replace(sig, action=SignalAction.HOLD), equity=D(1), risk_fraction=D("0.01"),
                   risk_book=book)  # fmt: skip
