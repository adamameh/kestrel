"""Typed, read-only loaders from the local lake into kestrel_core types.

* ``load_bars``     raw 1m bars of one symbol (no adjustment of any kind)
* ``load_actions``  splits and cash dividends as ``CorporateAction``
* ``read_sessions`` / ``calendar_source``  the stored Alpaca calendar

Prices are stored as float64; each is converted with ``Decimal(repr(x))`` (the
shortest round-tripping decimal, e.g. 123.45), so no binary noise reaches money
math.

Sealed holdout (Phase 4B): every loader refuses or clips dates on or after the
governance holdout boundary unless given a live ``HoldoutGrant`` (only promotion
gets one). ``load_bars`` raises when asked for a sealed date instead of silently
returning less, so a research run cannot mistake a clipped window for a full one.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterable
from datetime import date, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Final

import duckdb
import pyarrow.parquet as pq

from kestrel_core.adjust import ActionKind, CorporateAction
from kestrel_core.bars import Bar
from kestrel_core.market_calendar import SessionSpec, StaticCalendarSource
from kestrel_lake.holdout import HoldoutGrant, HoldoutSealedError, readable_until
from kestrel_lake.query import _sealed_connect
from kestrel_lake.schemas import LakeError

__all__ = ["calendar_source", "load_actions", "load_bars", "read_sessions", "to_decimal"]

# Longest run of closed calendar days between two sessions we accept as "known"
# (weekend + holiday is 3-4). A longer hole means the stored calendar has a gap.
MAX_CLOSED_RUN_DAYS: Final = 5


def to_decimal(x: float) -> Decimal:
    return Decimal(repr(float(x)))


def read_sessions(root: Path, *, grant: HoldoutGrant | None = None) -> list[SessionSpec]:
    """Stored sessions before the holdout boundary (all of them with a live grant)."""
    return _read_sessions(root, readable_until(grant))


def _read_sessions(root: Path, cutoff: date | None) -> list[SessionSpec]:
    path = root / "calendar" / "sessions.parquet"
    if not path.exists():
        raise LakeError("no calendar in the lake; run the download first")
    out = []
    for r in pq.read_table(path).to_pylist():
        if cutoff is not None and r["day"] >= cutoff:
            continue
        oh, om = (int(x) for x in r["open_local"].split(":"))
        ch, cm = (int(x) for x in r["close_local"].split(":"))
        out.append(SessionSpec(day=r["day"], open=time(oh, om), close=time(ch, cm)))
    return out


def calendar_source(root: Path, *, grant: HoldoutGrant | None = None) -> StaticCalendarSource:
    """The stored calendar as a source covering its first..last session day.

    Raises if two consecutive sessions are more than MAX_CLOSED_RUN_DAYS apart: the
    days in between would be reported as closed without evidence (fail safe).
    """
    sessions = sorted(read_sessions(root, grant=grant), key=lambda s: s.day)
    if not sessions:
        raise LakeError("stored calendar is empty")
    for a, b in itertools.pairwise(sessions):
        if (b.day - a.day) > timedelta(days=MAX_CLOSED_RUN_DAYS):
            raise LakeError(f"calendar gap {a.day.isoformat()}..{b.day.isoformat()}")
    return StaticCalendarSource(sessions[0].day, sessions[-1].day, sessions)


def load_bars(
    root: Path, symbol: str, start: date, end: date, *, grant: HoldoutGrant | None = None
) -> list[Bar]:
    """Raw 1m bars of ``symbol`` with start <= trading date <= end, oldest first.

    Raises HoldoutSealedError if ``end`` reaches the sealed holdout without a grant.
    """
    cutoff = readable_until(grant)
    if cutoff is not None and end >= cutoff:
        raise HoldoutSealedError(
            f"{symbol} {start.isoformat()}..{end.isoformat()} reaches the sealed holdout "
            f"(sealed from {cutoff.isoformat()}); only promotion may read it"
        )
    return bars_from(_sealed_connect(root, grant), symbol, start, end)


def bars_from(con: duckdb.DuckDBPyConnection, symbol: str, start: date, end: date) -> list[Bar]:
    """Rows of an already scoped connection (kestrel_lake only). Closes it."""
    try:
        rows = con.execute(
            "SELECT ts, open, high, low, close, volume, trade_count, vwap FROM bars_1m "
            "WHERE symbol = ? AND CAST(ts AS DATE) BETWEEN ? AND ? ORDER BY ts",
            [symbol, start, end],
        ).fetchall()
    finally:
        con.close()
    return [
        Bar(
            symbol=symbol,
            ts=ts,
            minutes=1,
            open=to_decimal(o),
            high=to_decimal(h),
            low=to_decimal(lo),
            close=to_decimal(c),
            volume=int(v),
            trade_count=int(tc),
            vwap=None if vw is None else to_decimal(vw),
        )
        for ts, o, h, lo, c, v, tc, vw in rows
    ]


def load_actions(
    root: Path, symbols: Iterable[str], *, grant: HoldoutGrant | None = None
) -> list[CorporateAction]:
    """Splits and cash dividends with ex_date before the holdout (all with a grant)."""
    return actions_from(_sealed_connect(root, grant), symbols)


def actions_from(con: duckdb.DuckDBPyConnection, symbols: Iterable[str]) -> list[CorporateAction]:
    """Rows of an already scoped connection (kestrel_lake only). Closes it."""
    wanted = sorted(set(symbols))
    try:
        rows = con.execute(
            "SELECT symbol, ex_date, type, old_rate, new_rate, cash_rate FROM corporate_actions "
            "WHERE list_contains(?, symbol) ORDER BY symbol, ex_date, id",
            [wanted],
        ).fetchall()
    finally:
        con.close()
    out: list[CorporateAction] = []
    for sym, ex, typ, old, new, cash in rows:
        if typ in ("forward_split", "reverse_split"):
            if not old or not new:
                raise LakeError(f"{sym} split on {ex} has no rates")
            ratio = to_decimal(new) / to_decimal(old)
            out.append(CorporateAction(sym, ex, ActionKind.SPLIT, ratio=ratio))
        elif typ == "cash_dividend":
            if not cash:
                raise LakeError(f"{sym} dividend on {ex} has no cash rate")
            out.append(CorporateAction(sym, ex, ActionKind.DIVIDEND, cash=to_decimal(cash)))
        else:
            raise LakeError(f"unknown corporate action type {typ!r}")
    return out
