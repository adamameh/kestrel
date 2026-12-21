"""OHLCV bars shared by the backtester and (Phase 8) the live executor.

A ``Bar`` is identified by its start ``ts`` (UTC) and covers ``[ts, ts + minutes)``.
It is *completed* at ``end``; nothing may act on it before then (hard rule 6).
Prices are ``Decimal`` (raw, as traded); ``source_bars`` is how many 1m bars it was
built from (1 for a 1m bar; 0..5 cannot happen, a bucket with no 1m bars is no bar).

``resample`` is the single implementation of 5m bars (research and live alike).
Buckets are aligned to the UTC clock and never cross a session boundary: a bucket
must fit inside its session or the session is rejected (fail safe).
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Final

from kestrel_core.domain_types import ensure_utc
from kestrel_core.market_calendar import EXCHANGE_TZ

__all__ = ["SUPPORTED_MINUTES", "Bar", "BarError", "exchange_date", "resample"]

SUPPORTED_MINUTES: Final = (1, 5)


class BarError(ValueError):
    """A bar or bar sequence is malformed (order, alignment, OHLC, session edge)."""


def exchange_date(ts: datetime) -> date:
    """New York trading date of a UTC timestamp."""
    return ensure_utc(ts).astimezone(EXCHANGE_TZ).date()


@dataclass(frozen=True, slots=True)
class Bar:
    symbol: str
    ts: datetime
    minutes: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    trade_count: int
    vwap: Decimal | None = None
    source_bars: int = 1

    def __post_init__(self) -> None:
        ensure_utc(self.ts)
        if self.minutes not in SUPPORTED_MINUTES:
            raise BarError(f"unsupported bar size {self.minutes}m")
        for name in ("open", "high", "low", "close"):
            v = getattr(self, name)
            if not isinstance(v, Decimal) or not v.is_finite() or v <= 0:
                raise BarError(f"{name} must be a positive finite Decimal")
        if self.high < max(self.open, self.close) or self.low > min(self.open, self.close):
            raise BarError(f"OHLC inconsistent at {self.ts.isoformat()}")
        if self.vwap is not None and (
            not isinstance(self.vwap, Decimal) or not self.vwap.is_finite() or self.vwap <= 0
        ):
            raise BarError("vwap must be a positive finite Decimal when set")
        if self.volume < 0 or self.trade_count < 0:
            raise BarError("volume and trade_count must be >= 0")
        if not 1 <= self.source_bars <= self.minutes:
            raise BarError("source_bars out of range")

    @property
    def end(self) -> datetime:
        """When the bar is completed and may first be used by a signal."""
        return self.ts + timedelta(minutes=self.minutes)

    @property
    def day(self) -> date:
        return exchange_date(self.ts)


def _check_order(bars: Sequence[Bar]) -> None:
    for a, b in itertools.pairwise(bars):
        if b.symbol != a.symbol:
            raise BarError("bars from more than one symbol")
        if b.ts <= a.ts:
            raise BarError(f"bars not strictly increasing at {b.ts.isoformat()}")


def resample(
    bars: Sequence[Bar],
    minutes: int,
    session_bounds: Iterable[tuple[datetime, datetime]],
) -> list[Bar]:
    """Aggregate ordered 1m bars of one symbol into ``minutes`` bars.

    ``session_bounds`` are the (open_utc, close_utc) of every session the bars fall
    in. A 1m bar outside every session raises; so does a session whose open or close
    is not on the bucket grid.
    """
    if minutes not in SUPPORTED_MINUTES:
        raise BarError(f"unsupported bar size {minutes}m")
    if any(b.minutes != 1 for b in bars):
        raise BarError("resample takes 1m bars")
    _check_order(bars)
    if minutes == 1:
        return list(bars)
    step = timedelta(minutes=minutes)
    bounds = sorted(session_bounds)
    for o, c in bounds:
        for t in (o, c):
            if ensure_utc(t).timestamp() % step.total_seconds() != 0:
                raise BarError(f"session edge {t.isoformat()} is not on the {minutes}m grid")
    out: list[Bar] = []
    group: list[Bar] = []
    bi = 0

    def flush() -> None:
        if not group:
            return
        first, last = group[0], group[-1]
        vol = sum(g.volume for g in group)
        vw: Decimal | None = None
        if vol > 0 and all(g.vwap is not None for g in group):
            vw = sum((g.vwap * g.volume for g in group if g.vwap is not None), Decimal(0)) / vol
        out.append(
            Bar(
                symbol=first.symbol,
                ts=_bucket(first.ts, step),
                minutes=minutes,
                open=first.open,
                high=max(g.high for g in group),
                low=min(g.low for g in group),
                close=last.close,
                volume=vol,
                trade_count=sum(g.trade_count for g in group),
                vwap=vw,
                source_bars=len(group),
            )
        )
        group.clear()

    for b in bars:
        while bi < len(bounds) and b.ts >= bounds[bi][1]:
            bi += 1
        if bi >= len(bounds) or not bounds[bi][0] <= b.ts < bounds[bi][1]:
            raise BarError(f"1m bar at {b.ts.isoformat()} is outside every session")
        if group and _bucket(b.ts, step) != _bucket(group[0].ts, step):
            flush()
        group.append(b)
    flush()
    return out


def _bucket(ts: datetime, step: timedelta) -> datetime:
    secs = int(step.total_seconds())
    return datetime.fromtimestamp(int(ts.timestamp()) // secs * secs, tz=ts.tzinfo)
