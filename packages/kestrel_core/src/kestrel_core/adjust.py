"""Point-in-time (PIT) split and dividend adjustment for signals.

Signals compare price levels across days, so a split or a dividend between two
bars must not look like a price move. But a full back-adjustment (every action in
the table applied to every earlier bar) leaks the FUTURE into past levels: the
adjusted close of 2018 would depend on dividends paid in 2024. That is lookahead.

``pit_adjust(bars, actions, as_of)`` applies only actions with
``ex_date <= as_of``, and only to bars dated before that ex_date. A signal
evaluated at bar t passes ``as_of = date(t)``, so an action after t can never
change what the signal saw (tested).

Factors (price multipliers for bars before the ex_date):

* split: ``1 / ratio`` where ratio = new shares / old shares (volume x ratio).
* cash dividend: ``1 - cash / P``, where P is the close of the last bar before the
  ex_date inside the given window, restated to the ex-date share basis (splits
  in between). Only bars inside the window need adjusting, so the last such bar
  is always present when the factor matters. A factor <= 0 raises (fail safe).

Fills never use these prices: the backtester and executor trade raw prices.
"""

from __future__ import annotations

import itertools
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from enum import StrEnum

from kestrel_core.bars import Bar, BarError
from kestrel_core.domain_types import require_decimal

__all__ = ["ActionKind", "AdjustmentError", "CorporateAction", "pit_adjust"]


class AdjustmentError(ValueError):
    """Corporate-action data cannot be applied safely (bad ratio, dividend >= price)."""


class ActionKind(StrEnum):
    SPLIT = "split"
    DIVIDEND = "dividend"


@dataclass(frozen=True, slots=True)
class CorporateAction:
    symbol: str
    ex_date: date
    kind: ActionKind
    ratio: Decimal | None = None  # SPLIT: new shares per old share
    cash: Decimal | None = None  # DIVIDEND: cash per share, ex-date share basis

    def __post_init__(self) -> None:
        if self.kind is ActionKind.SPLIT:
            if self.ratio is None or self.cash is not None:
                raise AdjustmentError("a split has a ratio and no cash")
            if require_decimal("ratio", self.ratio) <= 0:
                raise AdjustmentError("split ratio must be > 0")
        else:
            if self.cash is None or self.ratio is not None:
                raise AdjustmentError("a dividend has cash and no ratio")
            if require_decimal("cash", self.cash) <= 0:
                raise AdjustmentError("dividend cash must be > 0")


def _split_factor(actions: Sequence[CorporateAction], after: date, upto: date) -> Decimal:
    """Product of 1/ratio for splits with after < ex_date <= upto."""
    f = Decimal(1)
    for a in actions:
        if a.kind is ActionKind.SPLIT and after < a.ex_date <= upto:
            assert a.ratio is not None  # noqa: S101 - narrowed by __post_init__
            f /= a.ratio
    return f


def _action_factors(
    live: Sequence[CorporateAction], days: Sequence[date], bars: Sequence[Bar]
) -> list[tuple[date, Decimal, Decimal]]:
    """(ex_date, price factor, volume factor) per action; dividends use the last
    pre-ex close in the window, restated to the ex-date share basis."""
    factors: list[tuple[date, Decimal, Decimal]] = []
    for a in live:
        if a.kind is ActionKind.SPLIT:
            assert a.ratio is not None  # noqa: S101 - narrowed by __post_init__
            factors.append((a.ex_date, 1 / a.ratio, a.ratio))
            continue
        assert a.cash is not None  # noqa: S101 - narrowed by __post_init__
        prior = [(d, b) for d, b in zip(days, bars, strict=True) if d < a.ex_date]
        pday, pbar = prior[-1]  # non-empty: callers keep only ex_date > first day
        p = pbar.close * _split_factor(live, pday, a.ex_date)
        f = 1 - a.cash / p
        if f <= 0:
            raise AdjustmentError(f"{pbar.symbol} dividend {a.cash} >= prior close {p}")
        factors.append((a.ex_date, f, Decimal(1)))
    return factors


def pit_adjust(bars: Sequence[Bar], actions: Sequence[CorporateAction], as_of: date) -> list[Bar]:
    """Return ``bars`` restated to the share basis of ``as_of``, using only the past."""
    if not bars:
        return []
    symbol = bars[0].symbol
    for a, b in itertools.pairwise(bars):
        if b.symbol != symbol or b.ts <= a.ts:
            raise BarError("pit_adjust takes ordered bars of one symbol")
    days = [b.day for b in bars]
    if days[-1] > as_of:
        raise AdjustmentError("bars after as_of: adjusting them would be lookahead")
    first = days[0]
    live = sorted(
        (a for a in actions if a.symbol == symbol and first < a.ex_date <= as_of),
        key=lambda a: (a.ex_date, a.kind),
    )
    if not live:
        return list(bars)

    factors = _action_factors(live, days, bars)

    out: list[Bar] = []
    for d, b in zip(days, bars, strict=True):
        pf, vf = Decimal(1), Decimal(1)
        for ex, f, v in factors:
            if d < ex:
                pf *= f
                vf *= v
        if pf == 1 and vf == 1:
            out.append(b)
            continue
        out.append(
            replace(
                b,
                open=b.open * pf,
                high=b.high * pf,
                low=b.low * pf,
                close=b.close * pf,
                vwap=None if b.vwap is None else b.vwap * pf,
                volume=int((b.volume * vf).to_integral_value()),
            )
        )
    return out
