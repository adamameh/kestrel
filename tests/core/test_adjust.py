"""Point-in-time split/dividend adjustment (owner: never full back-adjustment)."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from tests.backtester.helpers import DAY1, DAY2, DAY3, bar, et

from kestrel_core.adjust import ActionKind, AdjustmentError, CorporateAction, pit_adjust
from kestrel_core.bars import Bar, BarError

D = Decimal


def two_days() -> list[Bar]:
    return [
        bar(et(DAY1, 15, 58), 101, c=100, volume=500),
        bar(et(DAY1, 15, 59), 100, c=100, volume=1000),
        bar(et(DAY2, 9, 30), 99, c=99, volume=700),
    ]


def div(d: date, cash: str) -> CorporateAction:
    return CorporateAction("QQQ", d, ActionKind.DIVIDEND, cash=D(cash))


def split(d: date, ratio: str) -> CorporateAction:
    return CorporateAction("QQQ", d, ActionKind.SPLIT, ratio=D(ratio))


def test_dividend_factor_uses_last_close_before_ex_date() -> None:
    out = pit_adjust(two_days(), [div(DAY2, "1")], as_of=DAY2)
    f = 1 - D(1) / D(100)  # prior close 100
    assert [b.close for b in out] == [D(100) * f, D(100) * f, D(99)]
    assert out[0].open == D(101) * f
    assert [b.volume for b in out] == [500, 1000, 700]  # dividends leave volume alone
    assert out[2] == two_days()[2]  # ex-date bar untouched


def test_action_after_as_of_is_ignored() -> None:
    bars = two_days()[:2]
    assert pit_adjust(bars, [div(DAY2, "1"), split(DAY2, "2")], as_of=DAY1) == bars


def test_split_scales_prices_and_volume() -> None:
    out = pit_adjust(two_days(), [split(DAY2, "2")], as_of=DAY2)
    assert [b.close for b in out[:2]] == [D(50), D(50)]
    assert [b.volume for b in out] == [1000, 2000, 700]


def test_split_and_dividend_same_day_restate_prior_close_to_new_basis() -> None:
    out = pit_adjust(two_days(), [split(DAY2, "2"), div(DAY2, "0.5")], as_of=DAY2)
    # P = 100 / 2 = 50 on the ex-date basis; dividend factor 1 - 0.5/50 = 0.99.
    assert out[1].close == D(100) * (1 / D(2)) * D("0.99")


def test_actions_before_window_or_unrelated_symbol_ignored() -> None:
    bars = two_days()
    other = CorporateAction("TLT", DAY2, ActionKind.DIVIDEND, cash=D("0.3"))
    assert pit_adjust(bars, [div(DAY1, "1"), other], as_of=DAY2) == bars


def test_later_actions_compound_only_up_to_as_of() -> None:
    bars = [*two_days(), bar(et(DAY3, 9, 30), 98)]
    actions = [div(DAY2, "1"), div(DAY3, "0.98")]
    as2 = pit_adjust(bars[:3], actions, as_of=DAY2)
    as3 = pit_adjust(bars, actions, as_of=DAY3)
    assert as2[0].close == D(100) * D("0.99")
    # As of DAY3 the DAY3 dividend applies to everything before DAY3 too.
    f3 = 1 - D("0.98") / D(99)
    assert as3[0].close == D(100) * D("0.99") * f3
    assert as3[2].close == D(99) * f3


def test_bars_after_as_of_refused() -> None:
    with pytest.raises(AdjustmentError, match="lookahead"):
        pit_adjust(two_days(), [], as_of=DAY1)


def test_dividend_at_or_above_price_fails_safe() -> None:
    with pytest.raises(AdjustmentError):
        pit_adjust(two_days(), [div(DAY2, "100")], as_of=DAY2)


def test_unordered_or_mixed_bars_refused() -> None:
    b = two_days()
    with pytest.raises(BarError):
        pit_adjust([b[1], b[0]], [], as_of=DAY2)
    with pytest.raises(BarError):
        pit_adjust([b[0], bar(b[0].ts + timedelta(minutes=1), 1, symbol="TLT")], [], as_of=DAY2)


@pytest.mark.parametrize(
    "kw",
    [
        {"kind": ActionKind.SPLIT},
        {"kind": ActionKind.SPLIT, "ratio": D(0)},
        {"kind": ActionKind.SPLIT, "ratio": D(2), "cash": D(1)},
        {"kind": ActionKind.DIVIDEND},
        {"kind": ActionKind.DIVIDEND, "cash": D("-1")},
        {"kind": ActionKind.DIVIDEND, "cash": 1.0},
    ],
)
def test_corporate_action_validation(kw: dict[str, object]) -> None:
    with pytest.raises((AdjustmentError, TypeError)):
        CorporateAction("QQQ", DAY2, **kw)  # type: ignore[arg-type]
