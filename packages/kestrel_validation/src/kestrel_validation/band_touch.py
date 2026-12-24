"""How often the close came back inside the band on days that touched it (F56, P06).

    uv run python -m kestrel_validation.band_touch    # pre-holdout research data

The bands are the scored ones (``forecast_scorer.outcome_of``): previous close plus or minus
1.00 and 1.65 times the 20-session rolling volatility known at that close. The overall
inside rate is flattered by quiet days on which the band was never in play. A touch (the
session's high or low reaching the band) is known only afterwards, so this is a
DIAGNOSTIC: not a forecast target, not a gate, and it never enters the forecast ledger.

It does not read the forward lane: only the forecast jobs may (guard in
tests/lake/test_forward.py), and adding a reader is the owner's decision.
"""

from __future__ import annotations

import argparse
import math
import sys
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import date

from kestrel_models.base import DailySeries
from kestrel_models.forecaster import BANDS, Target, band_variance
from kestrel_validation.daily_prices import DayPrice
from kestrel_validation.ladder import SYMBOLS, refuse_sealed_rows
from kestrel_validation.references import load_prices

__all__ = ["BandTouch", "band_touch", "describe", "pooled"]


@dataclass(frozen=True)
class BandTouch:
    symbol: str
    band: Target
    days: int  # sessions with a defined band
    inside: int
    touched: int
    inside_after_touch: int
    first_day: date | None = None  # of the sessions with a defined band; None without any
    last_day: date | None = None

    @property
    def inside_rate(self) -> float | None:
        return self.inside / self.days if self.days else None

    @property
    def touch_day_rate(self) -> float | None:
        """Share of touch days that still closed inside; None without a touch."""
        return self.inside_after_touch / self.touched if self.touched else None


def band_touch(symbol: str, prices: Sequence[DayPrice]) -> list[BandTouch]:
    ret = tuple(p.ret for p in prices)
    # The band uses returns only; rv is required by the type and never read here.
    s = DailySeries(symbol, tuple(p.day for p in prices), ret, (1.0,) * len(ret))
    sigma = [math.sqrt(band_variance(s.slice(0, i))) for i in range(len(s))]
    out = []
    for band, k in BANDS.items():
        n = inside = touched = both = 0
        days: list[date] = []
        for p, sd in zip(prices, sigma, strict=True):
            if math.isnan(sd):
                continue
            reach = max(100 * math.log(p.high / p.base), -100 * math.log(p.low / p.base))
            is_in, hit = abs(p.ret) <= k * sd, reach >= k * sd
            n, inside, touched = n + 1, inside + is_in, touched + hit
            both += is_in and hit
            days.append(p.day)
        window = (days[0], days[-1]) if days else (None, None)
        out.append(BandTouch(symbol, band, n, inside, touched, both, *window))
    return out


def pooled(rows: Sequence[BandTouch]) -> list[BandTouch]:
    out = []
    for band in BANDS:
        of = [r for r in rows if r.band == band]
        out.append(BandTouch(
            "all", band, sum(r.days for r in of), sum(r.inside for r in of),
            sum(r.touched for r in of), sum(r.inside_after_touch for r in of),
            min((r.first_day for r in of if r.first_day), default=None),
            max((r.last_day for r in of if r.last_day), default=None),
        ))  # fmt: skip
    return out


def describe(r: BandTouch) -> str:
    """One printed line, never without its window."""

    def pct(x: float | None) -> str:
        return "n/a" if x is None else f"{x:.1%}"

    window = f"{r.first_day}..{r.last_day}" if r.first_day else "n/a"
    return (f"{r.symbol:<4} {r.band:<10} {window} days {r.days}, "
            f"closed inside {pct(r.inside_rate)}; "
            f"touched {r.touched}, of those closed inside {pct(r.touch_day_rate)}")  # fmt: skip


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Band hit rate on touch days. Diagnostic only.")
    ap.parse_args(argv)
    refuse_sealed_rows()
    with ProcessPoolExecutor(len(SYMBOLS)) as ex:
        prices = list(ex.map(load_prices, SYMBOLS))
    rows = [r for s, p in zip(SYMBOLS, prices, strict=True) for r in band_touch(s, p)]
    sys.stdout.write("Diagnostic only: a touch is known only after the fact.\n")
    for r in [*rows, *pooled(rows)]:
        sys.stdout.write(describe(r) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
