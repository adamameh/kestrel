"""Alpaca calendar API as a ``CalendarSource`` (hard rule 7).

GET /v2/calendar?start=YYYY-MM-DD&end=YYYY-MM-DD returns one row per trading
day with exchange-local ``open``/``close`` as "HH:MM". Rows are validated
strictly; anything unexpected raises ``CalendarDataError`` (fail closed).

Coverage: a successful response vouches for [start, last returned day]. Days
after the last returned session are left unknown rather than assumed closed,
in case the API has no data that far ahead.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, time, timedelta
from typing import Any, Final

from kestrel_core.errors import CalendarDataError
from kestrel_core.market_calendar import CalendarSnapshot, SessionSpec
from kestrel_ingest.alpaca_http import CALENDAR_URL, ReadOnlyAlpacaClient

__all__ = ["AlpacaCalendarSource", "fetch_sessions", "parse_calendar", "snapshot_from_sessions"]

_DATE_RE: Final = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TIME_RE: Final = re.compile(r"^(\d{2}):(\d{2})$")


def _parse_time(value: Any, field: str, day: str) -> time:
    if not isinstance(value, str) or not (m := _TIME_RE.match(value)):
        raise CalendarDataError(f"calendar {field} for {day} is not HH:MM")
    try:
        return time(int(m.group(1)), int(m.group(2)))
    except ValueError:
        raise CalendarDataError(f"calendar {field} for {day} is out of range") from None


def parse_calendar(rows: Any) -> list[SessionSpec]:
    if not isinstance(rows, list):
        raise CalendarDataError("calendar response is not a list")
    out: list[SessionSpec] = []
    seen: set[date] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise CalendarDataError("calendar row is not an object")
        d = row.get("date")
        if not isinstance(d, str) or not _DATE_RE.match(d):
            raise CalendarDataError("calendar row has no valid date")
        try:
            day = date.fromisoformat(d)
        except ValueError:
            raise CalendarDataError("calendar row has no valid date") from None
        if day in seen:
            raise CalendarDataError(f"duplicate calendar day {d}")
        seen.add(day)
        o = _parse_time(row.get("open"), "open", d)
        c = _parse_time(row.get("close"), "close", d)
        if o >= c:
            raise CalendarDataError(f"calendar open >= close on {d}")
        out.append(SessionSpec(day=day, open=o, close=c))
    out.sort(key=lambda s: s.day)
    return out


def fetch_sessions(client: ReadOnlyAlpacaClient, start: date, end: date) -> list[SessionSpec]:
    if start > end:
        raise ValueError("start must be <= end")
    rows = client.get_json(CALENDAR_URL, {"start": start.isoformat(), "end": end.isoformat()})
    sessions = parse_calendar(rows)
    for s in sessions:
        if not start <= s.day <= end:
            raise CalendarDataError("calendar returned a day outside the requested range")
    return sessions


def snapshot_from_sessions(
    start: date, end: date, sessions: Sequence[SessionSpec]
) -> CalendarSnapshot:
    if not sessions:
        return CalendarSnapshot(covered_start=start, covered_end=start - timedelta(days=1))
    covered_end = min(end, max(s.day for s in sessions))
    return CalendarSnapshot(
        covered_start=start,
        covered_end=covered_end,
        sessions=tuple(s for s in sessions if s.day <= covered_end),
    )


class AlpacaCalendarSource:
    """``CalendarSource`` backed by Alpaca's calendar endpoint."""

    def __init__(self, client: ReadOnlyAlpacaClient) -> None:
        self._client = client

    def fetch(self, start: date, end: date) -> CalendarSnapshot:
        return snapshot_from_sessions(start, end, fetch_sessions(self._client, start, end))
