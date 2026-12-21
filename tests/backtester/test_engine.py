"""Backtester fill rules, costs, EOD flatten, determinism and the scorecard format."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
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
    zero_costs,
)
from tests.core.test_signals import RICH, random_walk

from kestrel_alerts.scorecard import compute_scorecard
from kestrel_backtester.costs import CostError
from kestrel_backtester.engine import BacktestConfig, run_backtest
from kestrel_core.adjust import ActionKind, CorporateAction
from kestrel_core.bars import Bar, BarError
from kestrel_core.risk import RiskBucketConfig

D = Decimal
AT_3 = {"entry": {"all_of": [{"left": {"kind": "minutes_since_open"}, "op": "ge",
                              "right": {"kind": "const", "value": 3}}]}}  # fmt: skip


def at(i: int, d: date = DAY1) -> Any:
    return et(d, 9, 30) + timedelta(minutes=i)


def with_bar(bars: list[Bar], i: int, *args: Any, **kw: Any) -> list[Bar]:
    out = list(bars)
    out[i] = bar(out[i].ts, *args, symbol=out[i].symbol, **kw)
    return out


# ------------------------------------------------------------------ next-bar fills


def test_entry_fills_at_next_bar_open_never_signal_close() -> None:
    bars = with_bar(flat_session(DAY1), 3, "100.5", c=100)
    res = run(spec(**AT_3), {"QQQ": bars})
    [t] = res.trades
    assert t.signal_entry_price == D(100)  # close of bar 2 (decided at 09:33)
    assert t.entry_ts == at(3)  # bar 3 is the next bar
    assert t.entry_fill_price == D("100.5")  # its open, not the signal close
    assert t.qty == 1000  # 1% of 100k over a 1.00 stop distance
    assert (t.exit_reason, t.exit_ts) == ("eod_flatten", at(25))  # decided 09:55, next open


def test_exit_signal_fills_at_next_open() -> None:
    s = spec(**AT_3, exit={"all_of": [{"left": {"kind": "minutes_since_open"}, "op": "ge",
                                       "right": {"kind": "const", "value": 8}}]})  # fmt: skip
    bars = with_bar(flat_session(DAY1), 8, "100.7", c=100)
    [t] = run(s, {"QQQ": bars}).trades
    assert (t.exit_reason, t.exit_ts, t.exit_fill_price) == ("rule_exit", at(8), D("100.7"))
    assert t.signal_exit_price == D(100)


# ------------------------------------------------------------------ stops and targets


def test_stop_gap_through_fills_at_the_worse_open() -> None:
    bars = with_bar(flat_session(DAY1), 6, 98, 98, "97.5", 98)
    res = run(spec(**AT_3), {"QQQ": bars})
    [t] = res.trades
    assert (t.exit_reason, t.exit_fill_price, t.signal_exit_price) == ("stop_gap", D(98), D(99))
    assert any(e.kind == "stop_gap_through" for e in res.events)


def test_stop_touched_fills_at_stop() -> None:
    bars = with_bar(flat_session(DAY1), 6, 100, 100, "98.5", 100)
    [t] = run(spec(**AT_3), {"QQQ": bars}).trades
    assert (t.exit_reason, t.exit_fill_price, t.exit_ts) == ("stop", D(99), at(6))


def test_short_stop_gap_through() -> None:
    bars = with_bar(flat_session(DAY1), 6, 102, "102.5", 102, 102)
    [t] = run(spec(**AT_3, direction="short"), {"QQQ": bars}).trades
    assert (t.exit_reason, t.exit_fill_price) == ("stop_gap", D(102))
    assert t.net_pnl == D(-2000)  # 1000 shares x (100 - 102)


def test_entry_gapping_through_stop_exits_at_the_same_open() -> None:
    bars = with_bar(flat_session(DAY1), 3, 98, 98, 98, 98)
    [t] = run(spec(**AT_3), {"QQQ": bars}).trades
    assert t.entry_ts == t.exit_ts == at(3)
    assert (t.entry_fill_price, t.exit_fill_price, t.exit_reason) == (D(98), D(98), "stop_gap")


def test_stop_wins_when_stop_and_target_share_a_bar() -> None:
    bars = with_bar(flat_session(DAY1), 6, 100, "101.5", "98.5", 100)
    [t] = run(spec(**AT_3, target={"r_multiple": "1"}), {"QQQ": bars}).trades
    assert (t.exit_reason, t.exit_fill_price) == ("stop", D(99))


def test_target_needs_trade_through_or_better_open() -> None:
    s = spec(**AT_3, target={"r_multiple": "1"})  # target 101.00
    touch = with_bar(flat_session(DAY1), 6, 100, 101, 100, 100)
    through = with_bar(touch, 7, 100, "101.01", 100, 100)
    [t] = run(s, {"QQQ": through}).trades
    assert (t.exit_reason, t.exit_ts, t.exit_fill_price) == ("target", at(7), D(101))
    gap = with_bar(flat_session(DAY1), 7, 102, 102, 102, 102)
    [g] = run(s, {"QQQ": gap}).trades
    assert (g.exit_reason, g.exit_fill_price) == ("target", D(102))


# ------------------------------------------------------------------ stale / thin prints


def test_missing_next_bar_cancels_entry() -> None:
    bars = flat_session(DAY1)
    del bars[3]
    res = run(spec(**AT_3), {"QQQ": bars})
    assert res.trades == ()
    assert [(e.kind, e.detail) for e in res.events] == [("entry_cancelled", "no_next_bar")]


def test_thin_fill_bar_does_not_cancel_entry_it_costs_more() -> None:
    """The fill bar's trade count is known only at its end; using it to skip the
    entry would select trades on future data. It only widens the impact."""
    bars = flat_session(DAY1)
    bars[3] = replace(bars[3], trade_count=4)  # below thin_trades_1m=20
    [t] = run(spec(**AT_3), {"QQQ": bars}, costs=explicit_costs()).trades
    assert (t.entry_ts, t.entry_fill_price) == (at(3), D("100.10"))  # 10 bps, not 5


def test_exact_costs_and_thin_and_gap_multipliers() -> None:
    bars = flat_session(DAY1)
    [t] = run(spec(**AT_3), {"QQQ": bars}, costs=explicit_costs()).trades
    # Impact 2 + 3 = 5 bps each side; commission 1 bps both sides; sell fee 1 bps.
    assert t.entry_fill_price == D("100.05")
    assert t.exit_fill_price == D("99.95")
    assert t.fees == D("10.01") + D("19.99")  # ceil(100050 x 1bp), ceil(99950 x 2bp)
    assert t.net_pnl == D("-130.00")
    assert t.entry_slippage_bps == D("5.00")

    thin = list(bars)
    thin[25] = replace(thin[25], trade_count=10)  # exit bar below thin_trades_1m=20
    [tt] = run(spec(**AT_3), {"QQQ": thin}, costs=explicit_costs()).trades
    assert tt.exit_fill_price == D("99.90")  # 10 bps

    gapped = list(bars)
    del gapped[25]  # flatten exit fills one bar late
    [tg] = run(spec(**AT_3), {"QQQ": gapped}, costs=explicit_costs()).trades
    assert (tg.exit_ts, tg.exit_fill_price) == (at(26), D("99.90"))


def test_stress_levels_are_strictly_worse() -> None:
    s = spec(**RICH)
    bars = random_walk(3)
    res = {k: run(s, {"QQQ": bars}, costs=explicit_costs(), stress=k) for k in (1, 2, 3)}
    assert res[1].trades, "fixture must trade"
    assert res[1].ending_equity > res[2].ending_equity > res[3].ending_equity
    t1, t3 = res[1].trades[0], res[3].trades[0]
    assert t1.entry_ts == t3.entry_ts
    assert t3.entry_fill_price > t1.entry_fill_price
    assert len({r.stamp.config_hash for r in res.values()}) == 3


# ------------------------------------------------------------------ EOD flatten


def test_eod_forced_close_when_no_bar_after_flatten_start() -> None:
    bars = flat_session(DAY1, minutes=20)  # data stops at 09:50, before the 09:55 window
    res = run(spec(**AT_3), {"QQQ": bars})
    [t] = res.trades
    assert (t.exit_reason, t.exit_ts, t.exit_fill_price) == ("eod_forced", at(20), D(100))
    assert any(e.kind == "eod_forced_close" for e in res.events)
    [c] = run(spec(**AT_3), {"QQQ": bars}, costs=explicit_costs()).trades
    assert c.exit_fill_price == D("99.90")  # no later print: gap multiplier (10 bps)


def test_flatten_signal_on_last_bar_fills_at_its_close_with_gap_penalty() -> None:
    bars = flat_session(DAY1, minutes=25)  # last bar ends exactly at flatten start
    res = run(spec(**AT_3), {"QQQ": bars})
    [t] = res.trades
    assert (t.exit_reason, t.exit_ts) == ("eod_flatten", at(25))
    assert ("exit_at_last_close", "eod_flatten") in [(e.kind, e.detail) for e in res.events]
    [c] = run(spec(**AT_3), {"QQQ": bars}, costs=explicit_costs()).trades
    assert c.exit_fill_price == D("99.90")  # never the cheap 5 bps of an on-time fill


def test_missing_session_resets_history_and_is_logged() -> None:
    s = spec(entry={"all_of": [{"left": {"kind": "price"}, "op": "gt",
                                "right": {"kind": "sma", "period": 20}}]})  # fmt: skip
    bars = flat_session(DAY1, 100) + flat_session(DAY3, 101)  # DAY2 is a session: missing
    res = run(s, {"QQQ": bars})
    assert ("missing_session", "history reset") in [(e.kind, e.detail) for e in res.events]
    # Without the reset, SMA(20) over DAY1 (100) would let the first DAY3 bar enter.
    assert all(t.entry_ts >= at(20, DAY3) for t in res.trades)


def test_all_fills_at_a_timestamp_happen_before_any_decision() -> None:
    """Review finding: GLD (sorted first) deciding at T must see QQQ's stop at T."""
    s = spec(universe=["GLD", "QQQ"], entry={"all_of": [{"left": {"kind": "price"}, "op": "gt",
             "right": {"kind": "const", "value": 100.5}}]})  # fmt: skip
    qqq = with_bar(flat_session(DAY1, 101), 6, 101, 101, "99.9", 101)  # stop 99.99 hit
    gld = with_bar(flat_session(DAY1, 100, symbol="GLD"), 6, 100, 101, 100, 101)
    tight = RiskBucketConfig(symbol_buckets={"GLD": "bk", "QQQ": "bk"},
                             bucket_cap_fractions={"bk": D("0.01")},
                             portfolio_cap_fraction=D("0.01"))  # fmt: skip
    res = run_backtest(
        s, bars_1m={"GLD": gld, "QQQ": qqq}, actions=(), calendar=calendar(),
        costs=zero_costs(["GLD", "QQQ"]),
        config=BacktestConfig(starting_equity=D(100000), risk=tight), stress=1, git_sha="t",
    )  # fmt: skip
    by = {t.symbol: t for t in res.trades}
    assert by["QQQ"].exit_reason == "stop"
    assert by["QQQ"].net_pnl == D("-999.90")  # 990 x 1.01
    g = by["GLD"]  # entered at bar 7 with the post-stop equity and freed risk room
    assert g.entry_ts == at(7)
    assert g.qty == 980  # floor(99000.10 x 1% / 1.01)


def test_nothing_is_held_overnight_and_dividends_never_accrue() -> None:
    s = spec(**RICH)
    bars = random_walk(5)
    divs = [CorporateAction("QQQ", DAY2, ActionKind.DIVIDEND, cash=D("0.5"))]
    res = run(s, {"QQQ": bars}, actions=divs)
    assert res.trades
    for t in res.trades:
        assert t.entry_ts.date() == t.exit_ts.date()
        assert t.dividend_cash == 0


def test_backtest_trades_before_a_later_dividend_are_unchanged() -> None:
    """Owner's PIT rule through the whole pipeline: adding a DAY3 dividend cannot
    change any DAY1/DAY2 trade."""
    s = spec(**RICH)
    bars = random_walk(5)
    base = run(s, {"QQQ": bars})
    div3 = CorporateAction("QQQ", DAY3, ActionKind.DIVIDEND, cash=D("2"))
    later = run(s, {"QQQ": bars}, actions=[div3])
    early = [t for t in base.trades if t.entry_ts.date() < DAY3]
    assert early, "fixture must trade before DAY3"
    assert [t for t in later.trades if t.entry_ts.date() < DAY3] == early


# ------------------------------------------------------------------ 5m bars


def test_five_minute_bars_fill_at_next_5m_open() -> None:
    s = spec(**{**AT_3, "bar_minutes": 5})
    bars = with_bar(flat_session(DAY1), 5, "100.3", c=100)  # first 1m of the 09:35 bucket
    res = run(s, {"QQQ": bars})
    [t] = res.trades
    assert (t.entry_ts, t.entry_fill_price) == (at(5), D("100.3"))  # signal at 09:35
    assert (t.exit_reason, t.exit_ts) == ("eod_flatten", at(25))  # 09:50 bar ends 09:55; 09:55 open


# ------------------------------------------------------------------ output


def test_deterministic_json_and_stamp() -> None:
    s = spec(**RICH)
    bars = random_walk(9)
    a = run(s, {"QQQ": bars}, costs=explicit_costs())
    b = run(s, {"QQQ": bars}, costs=explicit_costs())
    assert a.to_json() == b.to_json()
    assert a.stamp.git_sha == "test-sha"
    assert a.stamp.spec_hash == s.spec_hash()
    changed = list(bars)
    changed[40] = replace(changed[40], volume=changed[40].volume + 1)
    c = run(s, {"QQQ": changed}, costs=explicit_costs())
    assert c.stamp.data_hash != a.stamp.data_hash
    assert c.stamp.config_hash == a.stamp.config_hash


def test_trades_feed_the_alerts_scorecard() -> None:
    s = spec(**RICH)
    res = run(s, {"QQQ": random_walk(4)}, costs=explicit_costs())
    assert res.trades
    card = compute_scorecard(s.strategy_id, res.trades, starting_equity=res.starting_equity)
    assert card.trades == len(res.trades)
    assert card.net_pnl == (res.ending_equity - res.starting_equity).quantize(D("0.01"))
    assert card.avg_entry_slippage_bps is not None


# ------------------------------------------------------------------ fail safe


def test_refuses_missing_costs_bars_or_closed_day() -> None:
    s = spec(**AT_3)
    with pytest.raises(CostError):
        run(s, {"QQQ": flat_session(DAY1)}, costs=zero_costs(["TLT"]))
    with pytest.raises(ValueError, match="no bars"):
        run(s, {})
    with pytest.raises(BarError, match="closed day"):
        run(s, {"QQQ": flat_session(DAY1)}, cal=calendar([DAY2]))
    with pytest.raises(ValueError, match="stress"):
        run(s, {"QQQ": flat_session(DAY1)}, stress=4)


@pytest.mark.parametrize("k", [35, 61, 80])
def test_future_bars_cannot_change_past_trades(k: int) -> None:
    s = spec(**RICH)
    base = random_walk(8)
    ref = run(s, {"QQQ": base}, costs=explicit_costs())
    future = [replace(b, open=b.open * 2, high=b.high * 3, low=b.low / 2,
                      close=b.high, volume=b.volume + 5) for b in base[k + 1 :]]  # fmt: skip
    got = run(s, {"QQQ": base[: k + 1] + future}, costs=explicit_costs())
    cut = base[k + 1].ts
    done_ref = [t for t in ref.trades if t.exit_ts < cut]
    assert done_ref, "fixture must close trades before the cut"
    assert [t for t in got.trades if t.exit_ts < cut] == done_ref
    assert [e for e in got.events if e.ts < cut] == [e for e in ref.events if e.ts < cut]


def test_gap_at_entry_past_risk_cap_is_logged() -> None:
    """Sizing uses the signal close; a worse fill can exceed the cap (gap risk). Logged."""
    tight = RiskBucketConfig(symbol_buckets={"QQQ": "bk"}, bucket_cap_fractions={"bk": D("0.01")},
                             portfolio_cap_fraction=D("0.02"))  # fmt: skip
    bars = with_bar(flat_session(DAY1), 3, "100.5", c=100)  # fill 100.5, stop 99: 1.5/share
    cfg = BacktestConfig(starting_equity=D(100000), risk=tight)

    def go(b: list[Bar]) -> Any:
        return run_backtest(spec(**AT_3), bars_1m={"QQQ": b}, actions=(), calendar=calendar(),
                            costs=zero_costs(), config=cfg, stress=1, git_sha="t")  # fmt: skip

    res = go(bars)
    assert res.trades[0].qty == 1000  # 1000 x 1.5 = 1500 open risk > 1000 bucket cap
    assert ("risk_cap_exceeded_on_fill", "bucket") in [(e.kind, e.detail) for e in res.events]
    calm = go(flat_session(DAY1))  # fill at the signal price: exactly at the cap, no event
    assert not [e for e in calm.events if e.kind == "risk_cap_exceeded_on_fill"]
