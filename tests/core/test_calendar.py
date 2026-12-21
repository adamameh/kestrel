"""Market calendar: holidays, early closes, DST, and fail-closed on missing data."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import pytest

from kestrel_core.errors import CalendarDataError
from kestrel_core.market_calendar import (
    CalendarSnapshot,
    MarketCalendar,
    SessionSpec,
    StaticCalendarSource,
)

# 2026 NYSE closures and early closes. Verified against a real Alpaca calendar
# snapshot (tests/fixtures/alpaca_calendar_2026.json) by test_fixture_matches_alpaca_2026.
HOLIDAYS = {
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3),
    date(2026, 5, 25), date(2026, 6, 19), date(2026, 7, 3), date(2026, 9, 7),
    date(2026, 11, 26), date(2026, 12, 25),
}  # fmt: skip
EARLY = {date(2026, 11, 27), date(2026, 12, 24)}
ALPACA_2026 = Path(__file__).resolve().parents[1] / "fixtures" / "alpaca_calendar_2026.json"


def fixture_sessions(start: date, end: date) -> list[SessionSpec]:
    out, d = [], start
    while d <= end:
        if d.weekday() < 5 and d not in HOLIDAYS:
            close = time(13, 0) if d in EARLY else time(16, 0)
            out.append(SessionSpec(d, time(9, 30), close))
        d += timedelta(days=1)
    return out


@pytest.fixture
def source() -> StaticCalendarSource:
    s, e = date(2026, 1, 1), date(2026, 12, 31)
    return StaticCalendarSource(s, e, fixture_sessions(s, e))


@pytest.fixture
def cal(source: StaticCalendarSource) -> MarketCalendar:
    return MarketCalendar(source)


def utc(y: int, m: int, d: int, hh: int = 0, mm: int = 0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=UTC)


def test_regular_day_open_and_close_in_utc_winter(cal: MarketCalendar) -> None:
    s = cal.session_on(date(2026, 12, 21))
    assert s is not None
    assert s.open_utc == utc(2026, 12, 21, 14, 30)
    assert s.close_utc == utc(2026, 12, 21, 21, 0)


def test_holiday_is_closed(cal: MarketCalendar) -> None:
    assert cal.session_on(date(2026, 11, 26)) is None
    assert not cal.is_open(utc(2026, 11, 26, 16, 0))
    assert cal.flatten_window(date(2026, 11, 26)) is None


def test_weekend_is_closed(cal: MarketCalendar) -> None:
    assert cal.session_on(date(2026, 12, 19)) is None


def test_early_close_closes_at_13_et(cal: MarketCalendar) -> None:
    s = cal.session_on(date(2026, 11, 27))
    assert s is not None
    assert s.close_utc == utc(2026, 11, 27, 18, 0)  # 13:00 EST
    assert cal.is_open(utc(2026, 11, 27, 17, 59))
    assert not cal.is_open(utc(2026, 11, 27, 18, 0))  # close is exclusive
    assert not cal.is_open(utc(2026, 11, 27, 20, 0))  # would be open on a normal day


def test_early_close_moves_flatten_window(cal: MarketCalendar) -> None:
    w = cal.flatten_window(date(2026, 11, 27))
    assert w is not None
    assert w.start_utc == utc(2026, 11, 27, 17, 45)
    assert w.end_utc == utc(2026, 11, 27, 18, 0)
    assert cal.in_flatten_window(utc(2026, 11, 27, 17, 50))
    assert not cal.in_flatten_window(utc(2026, 11, 27, 20, 50))


def test_time_to_close_on_early_close(cal: MarketCalendar) -> None:
    assert cal.time_to_close(utc(2026, 12, 24, 17, 0)) == timedelta(hours=1)
    assert cal.time_to_close(utc(2026, 12, 24, 19, 0)) is None


@pytest.mark.parametrize(
    ("day", "open_hour"),
    [
        (date(2026, 3, 6), 14),  # Friday before DST starts: EST
        (date(2026, 3, 9), 13),  # Monday after DST starts: EDT
        (date(2026, 10, 30), 13),  # Friday before DST ends: EDT
        (date(2026, 11, 2), 14),  # Monday after DST ends: EST
    ],
)
def test_dst_transitions_shift_utc_open(cal: MarketCalendar, day: date, open_hour: int) -> None:
    s = cal.session_on(day)
    assert s is not None
    assert s.open_utc == datetime.combine(day, time(open_hour, 30), tzinfo=UTC)


def test_next_open_skips_holiday_and_weekend(cal: MarketCalendar) -> None:
    # After close Wed Dec 23 -> Thu Dec 24 open.
    assert cal.next_open(utc(2026, 12, 23, 22, 0)) == utc(2026, 12, 24, 14, 30)
    # After early close Thu Dec 24 -> skip Fri 25 holiday and weekend -> Mon Dec 28.
    assert cal.next_open(utc(2026, 12, 24, 18, 0)) == utc(2026, 12, 28, 14, 30)


def test_next_open_during_session_is_tomorrow(cal: MarketCalendar) -> None:
    assert cal.next_open(utc(2026, 12, 21, 16, 0)) == utc(2026, 12, 22, 14, 30)


def test_naive_datetime_rejected(cal: MarketCalendar) -> None:
    with pytest.raises(ValueError, match="naive"):
        cal.is_open(datetime(2026, 12, 21, 15, 0))  # noqa: DTZ001


def test_date_outside_source_coverage_raises(cal: MarketCalendar) -> None:
    with pytest.raises(CalendarDataError):
        cal.session_on(date(2027, 1, 4))
    with pytest.raises(CalendarDataError):
        cal.is_open(utc(2025, 12, 31, 16, 0))


def test_next_open_past_coverage_raises(cal: MarketCalendar) -> None:
    with pytest.raises(CalendarDataError):
        cal.next_open(utc(2026, 12, 31, 22, 0))


def test_results_are_cached(source: StaticCalendarSource, cal: MarketCalendar) -> None:
    for d in range(1, 20):
        cal.session_on(date(2026, 12, d))
    assert source.fetch_count == 1


class _BadSource:
    def __init__(self, snap: CalendarSnapshot) -> None:
        self.snap = snap

    def fetch(self, start: date, end: date) -> CalendarSnapshot:  # noqa: ARG002
        return self.snap


@pytest.mark.parametrize(
    "sessions",
    [
        [SessionSpec(date(2026, 1, 5), time(16, 0), time(9, 30))],  # open after close
        [SessionSpec(date(2026, 1, 5), time(9, 30), time(16, 0))] * 2,  # duplicate
        [SessionSpec(date(2026, 2, 5), time(9, 30), time(16, 0))],  # outside coverage
    ],
)
def test_inconsistent_source_data_raises(sessions: list[SessionSpec]) -> None:
    snap = CalendarSnapshot(date(2026, 1, 1), date(2026, 1, 31), tuple(sessions))
    with pytest.raises(CalendarDataError):
        MarketCalendar(_BadSource(snap)).session_on(date(2026, 1, 5))


def test_flatten_lead_is_configurable(source: StaticCalendarSource) -> None:
    cal = MarketCalendar(source, flatten_lead=timedelta(minutes=30))
    w = cal.flatten_window(date(2026, 12, 24))
    assert w is not None
    assert w.start_utc == utc(2026, 12, 24, 17, 30)


def _alpaca_2026() -> list[SessionSpec]:
    body = json.loads(ALPACA_2026.read_text())
    assert body["source"] == "alpaca GET /v2/calendar"
    assert (body["start"], body["end"]) == ("2026-01-01", "2026-12-31")
    return [
        SessionSpec(date.fromisoformat(r["date"]), time.fromisoformat(r["open"]),
                    time.fromisoformat(r["close"]))
        for r in body["sessions"]
    ]  # fmt: skip


def test_fixture_matches_alpaca_2026() -> None:
    """Phase 1 follow-up: fixture holidays and early closes equal Alpaca's real calendar."""
    real = _alpaca_2026()
    assert len(real) == 251
    assert fixture_sessions(date(2026, 1, 1), date(2026, 12, 31)) == real


def test_alpaca_2026_holidays_and_early_closes() -> None:
    real = {s.day: s for s in _alpaca_2026()}
    weekdays = [date(2026, 1, 1) + timedelta(days=i) for i in range(365)]
    closed = {d for d in weekdays if d.weekday() < 5 and d not in real}
    assert closed == HOLIDAYS
    assert {d for d, s in real.items() if s.close != time(16, 0)} == EARLY
    assert all(s.open == time(9, 30) for s in real.values())
    assert all(d.weekday() < 5 for d in real)


def test_market_calendar_on_real_2026_data() -> None:
    real = _alpaca_2026()
    cal = MarketCalendar(StaticCalendarSource(date(2026, 1, 1), date(2026, 12, 31), real))
    assert cal.session_on(date(2026, 4, 3)) is None  # Good Friday
    early = cal.session_on(date(2026, 12, 24))
    assert early is not None
    assert early.close_utc == utc(2026, 12, 24, 18, 0)
    # After the Dec 24 early close, the next open skips Christmas to Mon Dec 28.
    assert cal.next_open(utc(2026, 12, 24, 18, 30)) == utc(2026, 12, 28, 14, 30)
