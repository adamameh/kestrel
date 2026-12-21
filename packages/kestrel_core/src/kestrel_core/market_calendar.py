"""Market calendar (hard rule 7).

Session open/close times come from a pluggable ``CalendarSource`` (Alpaca's calendar
API in production, a static fixture in tests). Nothing here assumes weekday trading,
a 16:00 close, or a fixed holiday list.

A source returns a ``CalendarSnapshot``: the inclusive date range it vouches for
plus the trading sessions inside it. A covered date with no session is a known
closed day (holiday/weekend). A date outside every snapshot is *unknown* and raises
``CalendarDataError``; callers must treat that as "do not trade" (hard rule 8).
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Final, Protocol
from zoneinfo import ZoneInfo

from kestrel_core.domain_types import ensure_utc
from kestrel_core.errors import CalendarDataError

__all__ = [
    "EXCHANGE_TZ",
    "CalendarSnapshot",
    "CalendarSource",
    "FlattenWindow",
    "MarketCalendar",
    "Session",
    "SessionSpec",
    "StaticCalendarSource",
]

EXCHANGE_TZ: Final = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class SessionSpec:
    """One trading day as a source reports it, in exchange-local wall time."""

    day: date
    open: time
    close: time


@dataclass(frozen=True)
class CalendarSnapshot:
    covered_start: date
    covered_end: date
    sessions: Sequence[SessionSpec] = field(default_factory=tuple)


class CalendarSource(Protocol):
    def fetch(self, start: date, end: date) -> CalendarSnapshot:
        """Return sessions for [start, end]. May cover less; must not lie about coverage."""
        ...


@dataclass(frozen=True)
class Session:
    """A trading session with UTC bounds: open <= t < close is open."""

    day: date
    open_utc: datetime
    close_utc: datetime


@dataclass(frozen=True)
class FlattenWindow:
    start_utc: datetime
    end_utc: datetime  # == session close


class StaticCalendarSource:
    """A source backed by fixed data. Used in tests and for offline replay."""

    def __init__(
        self, covered_start: date, covered_end: date, sessions: Sequence[SessionSpec]
    ) -> None:
        self._start = covered_start
        self._end = covered_end
        self._sessions = tuple(sessions)
        self.fetch_count = 0

    def fetch(self, start: date, end: date) -> CalendarSnapshot:
        self.fetch_count += 1
        lo, hi = max(start, self._start), min(end, self._end)
        if lo > hi:
            return CalendarSnapshot(covered_start=start, covered_end=start - timedelta(1))
        return CalendarSnapshot(
            covered_start=lo,
            covered_end=hi,
            sessions=tuple(s for s in self._sessions if lo <= s.day <= hi),
        )


def _local_to_utc(day: date, t: time) -> datetime:
    return ensure_utc(datetime.combine(day, t, tzinfo=EXCHANGE_TZ).astimezone(ZoneInfo("UTC")))


class MarketCalendar:
    """Answers session questions in UTC. Fails closed on any gap in source data."""

    def __init__(
        self,
        source: CalendarSource,
        *,
        fetch_days: int = 31,
        max_search_days: int = 14,
        flatten_lead: timedelta = timedelta(minutes=15),
    ) -> None:
        if fetch_days < 1 or max_search_days < 1:
            raise ValueError("fetch_days and max_search_days must be >= 1")
        if flatten_lead <= timedelta(0):
            raise ValueError("flatten_lead must be positive")
        self._source = source
        self._fetch_days = fetch_days
        self._max_search_days = max_search_days
        self._flatten_lead = flatten_lead
        self._known: dict[date, Session | None] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------ loading
    def _load(self, day: date) -> None:
        snap = self._source.fetch(day, day + timedelta(days=self._fetch_days - 1))
        if snap.covered_start > snap.covered_end:
            raise CalendarDataError(f"calendar source has no data for {day.isoformat()}")
        parsed: dict[date, Session] = {}
        for spec in snap.sessions:
            if not snap.covered_start <= spec.day <= snap.covered_end:
                raise CalendarDataError("session outside the snapshot's covered range")
            if spec.day in parsed:
                raise CalendarDataError(f"duplicate session for {spec.day.isoformat()}")
            if spec.open >= spec.close:
                raise CalendarDataError(f"open >= close on {spec.day.isoformat()}")
            parsed[spec.day] = Session(
                day=spec.day,
                open_utc=_local_to_utc(spec.day, spec.open),
                close_utc=_local_to_utc(spec.day, spec.close),
            )
        d = snap.covered_start
        while d <= snap.covered_end:
            self._known[d] = parsed.get(d)
            d += timedelta(days=1)

    def session_on(self, day: date) -> Session | None:
        """The session on exchange-local ``day``, or None if the market is closed."""
        with self._lock:
            if day not in self._known:
                self._load(day)
            if day not in self._known:
                raise CalendarDataError(f"calendar source does not cover {day.isoformat()}")
            return self._known[day]

    # ------------------------------------------------------------ queries
    @staticmethod
    def exchange_date(t: datetime) -> date:
        return ensure_utc(t).astimezone(EXCHANGE_TZ).date()

    def current_session(self, t: datetime) -> Session | None:
        """The session containing ``t``, or None if the market is closed at ``t``."""
        t = ensure_utc(t)
        s = self.session_on(self.exchange_date(t))
        if s is not None and s.open_utc <= t < s.close_utc:
            return s
        return None

    def is_open(self, t: datetime) -> bool:
        return self.current_session(t) is not None

    def time_to_close(self, t: datetime) -> timedelta | None:
        s = self.current_session(t)
        return None if s is None else s.close_utc - ensure_utc(t)

    def next_open(self, t: datetime) -> datetime:
        """The first session open strictly after ``t``."""
        t = ensure_utc(t)
        day = self.exchange_date(t)
        for i in range(self._max_search_days + 1):
            s = self.session_on(day + timedelta(days=i))
            if s is not None and s.open_utc > t:
                return s.open_utc
        raise CalendarDataError("no session open found within the search horizon")

    def flatten_window(self, day: date) -> FlattenWindow | None:
        """[close - lead, close) for ``day``; follows early closes. None if closed."""
        s = self.session_on(day)
        if s is None:
            return None
        start = max(s.close_utc - self._flatten_lead, s.open_utc)
        return FlattenWindow(start_utc=start, end_utc=s.close_utc)

    def in_flatten_window(self, t: datetime) -> bool:
        t = ensure_utc(t)
        w = self.flatten_window(self.exchange_date(t))
        return w is not None and w.start_utc <= t < w.end_utc
