"""One regular session per row, with the previous close on the same share basis (F56).

Shared by the P04 references and the P06 band report. Same rules as
``kestrel_models.daily``: a hole in the bars raises, and the previous close is restated
only for splits and dividends going ex on that very day (point in time).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from kestrel_core.adjust import CorporateAction, pit_adjust
from kestrel_core.bars import Bar
from kestrel_core.market_calendar import Session
from kestrel_models.base import FitError
from kestrel_models.daily import session_fault

__all__ = ["DayPrice", "daily_prices"]


@dataclass(frozen=True)
class DayPrice:
    day: date
    base: float  # previous close, restated for actions going ex today
    open: float
    high: float
    low: float
    close: float

    @property
    def ret(self) -> float:
        """Close-to-close log return in percent, dividends included."""
        return 100 * math.log(self.close / self.base)


def daily_prices(
    symbol: str,
    bars: Sequence[Bar],
    actions: Sequence[CorporateAction],
    sessions: Sequence[Session],
) -> list[DayPrice]:
    """One row per session after the first, which only supplies a previous close."""
    by_day: dict[date, list[Bar]] = {}
    for b in bars:
        by_day.setdefault(b.day, []).append(b)
    extra = set(by_day) - {s.day for s in sessions}
    if extra:
        raise FitError(f"{symbol}: bars on {min(extra)}, which is not a listed session")
    out: list[DayPrice] = []
    prev: Bar | None = None
    for s in sessions:
        day = by_day.get(s.day, [])
        fault = session_fault(day, s)
        if fault is not None:
            raise FitError(f"{symbol} {s.day}: {fault}")
        if prev is not None:
            base = pit_adjust([prev], actions, s.day)[0].close
            out.append(DayPrice(
                s.day, float(base), float(day[0].open), float(max(b.high for b in day)),
                float(min(b.low for b in day)), float(day[-1].close),
            ))  # fmt: skip
        prev = day[-1]
    return out
