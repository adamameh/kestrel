"""Historical 1-minute bars: fetch (paginated), parse, and regular-hours filter.

Alpaca returns all sessions (pre-market, regular, after-hours) and has no
regular-hours parameter, so we keep only bars with session open <= t < close
from the calendar, and count what was dropped.

Prices are stored RAW (``adjustment=raw``). Split adjustment happens in a
DuckDB view using the corporate-actions table (see ``query.py``).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Final

import pyarrow as pa

from kestrel_core.market_calendar import EXCHANGE_TZ, Session
from kestrel_ingest.alpaca_http import STOCK_BARS_URL, ReadOnlyAlpacaClient

__all__ = [
    "BAR_SCHEMA",
    "PAGE_LIMIT",
    "BarParseError",
    "Feed",
    "FilterStats",
    "fetch_bar_pages",
    "filter_regular_hours",
    "parse_bar",
    "parse_ts",
    "rows_to_table",
]

PAGE_LIMIT: Final = 10_000  # Alpaca maximum; applies across all symbols in a request
Feed = str  # "sip" or "iex"; validated at the CLI boundary
_FEEDS: Final = frozenset({"sip", "iex"})

BAR_SCHEMA: Final = pa.schema(
    [
        pa.field("ts", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("open", pa.float64(), nullable=False),
        pa.field("high", pa.float64(), nullable=False),
        pa.field("low", pa.float64(), nullable=False),
        pa.field("close", pa.float64(), nullable=False),
        pa.field("volume", pa.int64(), nullable=False),
        pa.field("trade_count", pa.int64(), nullable=False),
        pa.field("vwap", pa.float64(), nullable=False),
    ]
)

_FRACTION_RE: Final = re.compile(r"\.(\d{6})\d+")


class BarParseError(ValueError):
    """A bar from the API did not match the documented shape."""


def parse_ts(value: Any) -> datetime:
    """RFC-3339 (possibly with nanoseconds and 'Z') to an aware UTC datetime."""
    if not isinstance(value, str):
        raise BarParseError("bar t is not a string")
    text = _FRACTION_RE.sub(r".\1", value.replace("Z", "+00:00"))
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        raise BarParseError("bar t is not RFC-3339") from None
    if dt.tzinfo is None:
        raise BarParseError("bar t has no timezone")
    return dt.astimezone(UTC)


def _num(raw: Mapping[str, Any], key: str) -> float:
    v = raw.get(key)
    if isinstance(v, bool) or not isinstance(v, int | float):
        raise BarParseError(f"bar {key} is not a number")
    return float(v)


def _int(raw: Mapping[str, Any], key: str) -> int:
    v = _num(raw, key)
    if not v.is_integer():
        raise BarParseError(f"bar {key} is not an integer")
    return int(v)


def parse_bar(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise BarParseError("bar is not an object")
    return {
        "ts": parse_ts(raw.get("t")),
        "open": _num(raw, "o"),
        "high": _num(raw, "h"),
        "low": _num(raw, "l"),
        "close": _num(raw, "c"),
        "volume": _int(raw, "v"),
        "trade_count": _int(raw, "n"),
        "vwap": _num(raw, "vw"),
    }


def fetch_bar_pages(  # noqa: PLR0913 - mirrors the API query
    client: ReadOnlyAlpacaClient,
    symbol: str,
    start: datetime,
    end: datetime,
    *,
    feed: Feed,
    page_limit: int = PAGE_LIMIT,
) -> Iterator[list[dict[str, Any]]]:
    """Yield parsed bars for one symbol, one page at a time, ascending."""
    if feed not in _FEEDS:
        raise ValueError("feed must be 'sip' or 'iex'")
    params: dict[str, str | int] = {
        "symbols": symbol,
        "timeframe": "1Min",
        "start": start.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "end": end.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "limit": page_limit,
        "adjustment": "raw",
        "feed": feed,
        "sort": "asc",
    }
    seen_tokens: set[str] = set()
    while True:
        body = client.get_json(STOCK_BARS_URL, params)
        if not isinstance(body, dict) or "bars" not in body:
            raise BarParseError("bars response has no 'bars'")
        bars_by_symbol = body["bars"] or {}
        if not isinstance(bars_by_symbol, dict):
            raise BarParseError("'bars' is not an object")
        extra = set(bars_by_symbol) - {symbol}
        if extra:
            raise BarParseError("bars response contains an unrequested symbol")
        raw_list = bars_by_symbol.get(symbol) or []
        if not isinstance(raw_list, list):
            raise BarParseError("bars for symbol is not a list")
        yield [parse_bar(b) for b in raw_list]
        token = body.get("next_page_token")
        if not token:
            return
        if not isinstance(token, str) or token in seen_tokens:
            raise BarParseError("pagination token repeated or invalid; refusing to loop")
        seen_tokens.add(token)
        params["page_token"] = token


@dataclass
class FilterStats:
    kept: int = 0
    dropped_outside_session: int = 0  # pre/post market on a trading day
    dropped_closed_day: int = 0  # any bar on a day the calendar says is closed
    # Per closed day (exchange-local ISO date): bar count, volume, first/last bar
    # time in exchange-local HH:MM. Kept so closed-day bars can be explained.
    closed_days: dict[str, dict[str, Any]] = field(default_factory=dict)

    def note_closed_day(self, day: date, local_hhmm: str, volume: int) -> None:
        self.dropped_closed_day += 1
        rec = self.closed_days.setdefault(
            day.isoformat(), {"bars": 0, "volume": 0, "first": local_hhmm, "last": local_hhmm}
        )
        rec["bars"] += 1
        rec["volume"] += volume
        rec["first"] = min(rec["first"], local_hhmm)
        rec["last"] = max(rec["last"], local_hhmm)

    def add(self, other: FilterStats) -> None:
        self.kept += other.kept
        self.dropped_outside_session += other.dropped_outside_session
        self.dropped_closed_day += other.dropped_closed_day
        for d, o in other.closed_days.items():
            rec = self.closed_days.get(d)
            if rec is None:
                self.closed_days[d] = dict(o)
                continue
            rec["bars"] += o["bars"]
            rec["volume"] += o["volume"]
            rec["first"] = min(rec["first"], o["first"])
            rec["last"] = max(rec["last"], o["last"])


def filter_regular_hours(
    rows: list[dict[str, Any]],
    sessions: Mapping[date, Session],
    covered: tuple[date, date],
    exchange_date: Callable[[datetime], date],
) -> tuple[list[dict[str, Any]], FilterStats]:
    """Keep bars inside [open, close) of their exchange-local day's session.

    ``covered`` is the calendar's vouched range; a bar outside it raises, because
    we cannot tell whether its day was a session (fail closed).
    ``exchange_date`` maps a UTC datetime to its exchange-local date.
    """
    kept: list[dict[str, Any]] = []
    stats = FilterStats()
    lo, hi = covered
    for r in rows:
        day = exchange_date(r["ts"])
        if not lo <= day <= hi:
            raise BarParseError(f"bar on {day.isoformat()} is outside calendar coverage")
        s = sessions.get(day)
        if s is None:
            local = r["ts"].astimezone(EXCHANGE_TZ).strftime("%H:%M")
            stats.note_closed_day(day, local, int(r.get("volume", 0)))
        elif s.open_utc <= r["ts"] < s.close_utc:
            kept.append(r)
        else:
            stats.dropped_outside_session += 1
    stats.kept = len(kept)
    return kept, stats


def rows_to_table(rows: list[dict[str, Any]]) -> pa.Table:
    return pa.Table.from_pylist(rows, schema=BAR_SCHEMA)
