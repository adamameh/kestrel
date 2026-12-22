"""Regular-session 1m bars -> per-session returns and realized variance.

``ret``  100 x log(close_t / adjusted close_{t-1}); the previous close is restated for
         splits and dividends going ex on day t (``kestrel_core.adjust``, point in time).
``rv``   overnight return squared + squared 5-minute returns from the open to the close,
         so it measures the same close-to-close window as ``ret``.

The close is the last regular-hours bar's close (not the auction print). A session
with fewer than ``MIN_COVERAGE`` of its minutes raises: a hole is never bridged.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Collection, Sequence
from dataclasses import replace
from datetime import date, timedelta
from typing import Final

from kestrel_core.adjust import CorporateAction, pit_adjust
from kestrel_core.bars import Bar
from kestrel_core.market_calendar import Session
from kestrel_models.base import DailySeries, FitError

__all__ = ["MIN_COVERAGE", "daily_series", "session_fault"]

# 2016-2024: every session has its first and last minute; the thinnest (2016-02-22, a
# 47-minute gap in QQQ and TLT) has 87% of its minutes.
MIN_COVERAGE: Final = 0.85
STEP: Final = timedelta(minutes=5)


def _five_minute_closes(bars: Sequence[Bar], s: Session) -> list[float]:
    """Last trade at or before each 5-minute mark from the open to the close."""
    out: list[float] = []
    i, last, mark = 0, float(bars[0].open), s.open_utc + STEP
    while mark <= s.close_utc:
        while i < len(bars) and bars[i].end <= mark:
            last = float(bars[i].close)
            i += 1
        out.append(last)
        mark += STEP
    return out


def session_fault(day: Sequence[Bar], s: Session) -> str | None:
    """THE data-fault rule: why this session's bars are unusable, or None. It looks at
    which bars exist, never at prices, so it cannot depend on how a forecast did."""
    minutes = (s.close_utc - s.open_utc) / timedelta(minutes=1)
    if len(day) < MIN_COVERAGE * minutes:
        return f"{len(day)} of {minutes:.0f} minutes present"
    if any(b.ts < s.open_utc or b.end > s.close_utc for b in day):
        return "a bar lies outside the regular session"
    if any(b.ts <= a.ts for a, b in itertools.pairwise(day)):
        return "bars are duplicated or out of order"
    if day[0].ts != s.open_utc or day[-1].end != s.close_utc:
        # A cut-off download must never pass its last print off as the close.
        return "the first or last minute is missing"
    return None


def daily_series(
    symbol: str,
    bars: Sequence[Bar],
    actions: Sequence[CorporateAction],
    sessions: Sequence[Session],
    excluded: Collection[date] = (),
) -> DailySeries:
    """One row per session after the first (which only supplies a previous close).

    An ``excluded`` session has no row, and neither has the next one: its return would
    need the excluded session's close."""
    by_day: dict[date, list[Bar]] = {}
    for b in bars:
        by_day.setdefault(b.day, []).append(b)
    extra = set(by_day) - {s.day for s in sessions}
    if extra:
        raise FitError(f"{symbol}: bars on {min(extra)}, which is not a listed session")
    days, ret, rv = [], [], []
    prev: Bar | None = None
    for s in sessions:
        if s.day in excluded:
            prev = None
            continue
        day = by_day.get(s.day, [])
        fault = session_fault(day, s)
        if fault is not None:
            raise FitError(f"{symbol} {s.day}: {fault}")
        last = day[-1]
        if prev is not None:
            base = float(pit_adjust([prev], actions, s.day)[0].close)
            path = [base, float(day[0].open), *_five_minute_closes(day, s)]
            steps = [100 * math.log(b / a) for a, b in itertools.pairwise(path)]
            days.append(s.day)
            ret.append(100 * math.log(float(last.close) / base))
            rv.append(math.fsum(x * x for x in steps))
        prev = replace(last)
    return DailySeries(symbol, tuple(days), tuple(ret), tuple(rv))
