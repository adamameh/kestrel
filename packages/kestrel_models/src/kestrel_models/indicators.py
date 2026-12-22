"""Daily model values for strategy specs: ``garch_vol`` and the expected range.

The value for session t uses sessions before t only, and GARCH parameters fitted on
them only (refitted every ``REFIT`` sessions on at most ``WINDOW``). The parameters
frozen for the forward ledger are never used here: they saw later data, so in a
backtest they would be lookahead.

A value is None until there is enough history (20 sessions for the range, 500 for
GARCH), or if no fit has converged; rules that read it are then false.
"""

from __future__ import annotations

import contextlib
import math
from collections.abc import Sequence
from datetime import date
from typing import Final

from kestrel_core.adjust import CorporateAction, pit_adjust
from kestrel_core.bars import Bar
from kestrel_core.market_calendar import Session
from kestrel_core.signals import DailyValues
from kestrel_models import MODELS
from kestrel_models.base import DailySeries, FitError, Fitted
from kestrel_models.daily import daily_series

__all__ = ["POLICY", "daily_values", "values_from"]

WINDOW: Final = 1000
REFIT: Final = 21
# Stamped into the backtest's config hash.
POLICY: Final[dict[str, str]] = {"garch": f"garch11 r1 window={WINDOW} refit={REFIT}",
                                 "range": "rolling_std r1"}  # fmt: skip


def values_from(s: DailySeries) -> list[tuple[float | None, float | None]]:
    """(range_vol, garch_vol) for each index 0..len(s): entry i uses s[:i]."""
    roll, garch = MODELS["rolling_std"], MODELS["garch11"]
    fitted: Fitted | None = None
    out: list[tuple[float | None, float | None]] = []
    for i in range(len(s) + 1):
        past = s.slice(max(0, i - WINDOW), i)
        r = math.sqrt(roll.predict({}, past)) / 100 if i >= roll.min_history else None
        if i >= garch.min_fit and (i - garch.min_fit) % REFIT == 0:
            with contextlib.suppress(FitError):  # keep the previous parameters, if any
                fitted = garch.fit(past)
        g = None if fitted is None else math.sqrt(garch.forecast(fitted, past)) / 100
        out.append((r, g))
    return out


def daily_values(
    symbol: str,
    bars: Sequence[Bar],
    actions: Sequence[CorporateAction],
    sessions: Sequence[Session],
) -> dict[date, DailyValues]:
    """Values for every session with bars. A session with holes raises (daily_series)."""
    last: dict[date, Bar] = {}
    for b in bars:
        last[b.day] = b
    if not last:
        return {}
    # Every session between the first and last bar: a missing one raises, never bridged.
    known = [s for s in sessions if min(last) <= s.day <= max(last)]
    vals = values_from(daily_series(symbol, bars, actions, known))
    out = {known[0].day: DailyValues()}
    for i in range(1, len(known)):
        # Session i follows returns 1..i-1, i.e. the first i-1 rows of the series.
        prev = pit_adjust([last[known[i - 1].day]], actions, known[i].day)[0]
        r, g = vals[i - 1]
        out[known[i].day] = DailyValues(prev_close=float(prev.close), range_vol=r, garch_vol=g)
    return out
