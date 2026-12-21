"""Bars, calendar, corporate actions: strict parsing, pagination, regular-hours filter."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from typing import Any

import httpx2
import pytest
from tests.ingest.fakes import FakeAlpaca, et

from kestrel_core.errors import CalendarDataError
from kestrel_core.market_calendar import MarketCalendar, Session
from kestrel_ingest.alpaca_calendar import (
    AlpacaCalendarSource,
    fetch_sessions,
    parse_calendar,
    snapshot_from_sessions,
)
from kestrel_ingest.bars import (
    BarParseError,
    fetch_bar_pages,
    filter_regular_hours,
    parse_bar,
    parse_ts,
    rows_to_table,
)
from kestrel_ingest.corporate_actions import (
    CorporateActionParseError,
    fetch_corporate_actions,
    parse_actions,
)

GOOD_BAR = {
    "t": "2016-01-04T14:30:00Z",
    "o": 1,
    "h": 2,
    "l": 0.5,
    "c": 1.5,
    "v": 10,
    "n": 3,
    "vw": 1.2,
}


# ---------------------------------------------------------------- bars
def test_parse_ts_handles_z_and_nanoseconds() -> None:
    assert parse_ts("2016-01-04T14:30:00Z") == datetime(2016, 1, 4, 14, 30, tzinfo=UTC)
    assert parse_ts("2016-01-04T14:30:00.123456789Z").microsecond == 123456
    assert parse_ts("2016-01-04T09:30:00-05:00") == datetime(2016, 1, 4, 14, 30, tzinfo=UTC)


@pytest.mark.parametrize("bad", ["2016-01-04T14:30:00", "garbage", 1_451_917_800])
def test_parse_ts_rejects_naive_or_invalid(bad: Any) -> None:
    with pytest.raises(BarParseError):
        parse_ts(bad)


def test_parse_bar_maps_fields() -> None:
    b = parse_bar(GOOD_BAR)
    assert b["volume"] == 10
    assert isinstance(b["volume"], int)
    assert b["vwap"] == 1.2
    assert rows_to_table([b]).num_rows == 1


@pytest.mark.parametrize(
    "patch",
    [{"v": 1.5}, {"o": "1"}, {"n": True}, {"h": None}, {"t": None}],
)
def test_parse_bar_rejects_bad_fields(patch: dict[str, Any]) -> None:
    with pytest.raises(BarParseError):
        parse_bar({**GOOD_BAR, **patch})


def test_fetch_follows_pages_with_raw_adjustment(fake: FakeAlpaca) -> None:
    fake.page_size = 100
    c = fake.client()
    d = date(2016, 12, 28)
    pages = list(fetch_bar_pages(c, "SPY", et(d, 0, 0), et(d, 23, 59), feed="sip"))
    assert sum(len(p) for p in pages) == 540  # 08:00-17:00 ET
    assert len(pages) == 6
    q = fake.requests[0].url.params
    assert q["adjustment"] == "raw"
    assert q["feed"] == "sip"
    assert q["timeframe"] == "1Min"
    assert "page_token" not in q
    assert fake.requests[1].url.params["page_token"] == "100"


def test_fetch_rejects_repeated_page_token() -> None:
    def handler(_r: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"bars": {"SPY": [GOOD_BAR]}, "next_page_token": "x"})

    fake = FakeAlpaca(respond=handler)
    with pytest.raises(BarParseError, match="repeated"):
        list(
            fetch_bar_pages(
                fake.client(),
                "SPY",
                datetime(2016, 1, 4, tzinfo=UTC),
                datetime(2016, 1, 5, tzinfo=UTC),
                feed="sip",
            )
        )


def test_fetch_rejects_unrequested_symbol_and_bad_feed() -> None:
    def handler(_r: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json={"bars": {"QQQ": [GOOD_BAR]}, "next_page_token": None})

    fake = FakeAlpaca(respond=handler)
    t0, t1 = datetime(2016, 1, 4, tzinfo=UTC), datetime(2016, 1, 5, tzinfo=UTC)
    with pytest.raises(BarParseError, match="unrequested"):
        list(fetch_bar_pages(fake.client(), "SPY", t0, t1, feed="sip"))
    with pytest.raises(ValueError, match="feed"):
        list(fetch_bar_pages(fake.client(), "SPY", t0, t1, feed="otc"))


def _sess(d: date, close: time = time(16, 0)) -> Session:
    return Session(d, et(d, 9, 30), et(d, close.hour, close.minute))


def _bar(t: datetime) -> dict[str, Any]:
    return {"ts": t}


def _xdate(t: datetime) -> date:
    return MarketCalendar.exchange_date(t)


def test_regular_hours_filter_keeps_open_inclusive_close_exclusive() -> None:
    d, hol, early = date(2016, 12, 23), date(2016, 12, 26), date(2016, 11, 25)
    sessions = {d: _sess(d), early: _sess(early, time(13, 0))}
    rows = [
        _bar(et(d, 9, 29)),  # pre-market
        _bar(et(d, 9, 30)),  # open: kept
        _bar(et(d, 15, 59)),  # last minute: kept
        _bar(et(d, 16, 0)),  # close: dropped
        _bar(et(hol, 10, 0)),  # holiday
        _bar(et(early, 12, 59)),  # kept
        _bar(et(early, 13, 0)),  # after early close
    ]
    kept, st = filter_regular_hours(rows, sessions, (early, hol), _xdate)
    assert [r["ts"] for r in kept] == [et(d, 9, 30), et(d, 15, 59), et(early, 12, 59)]
    assert (st.kept, st.dropped_outside_session, st.dropped_closed_day) == (3, 3, 1)


def test_regular_hours_filter_fails_closed_outside_calendar_coverage() -> None:
    d = date(2016, 12, 23)
    with pytest.raises(BarParseError, match="coverage"):
        filter_regular_hours(
            [_bar(et(d, 10, 0))], {}, (date(2017, 1, 1), date(2017, 1, 31)), _xdate
        )


# ---------------------------------------------------------------- calendar
def test_parse_calendar_ok_and_sorted() -> None:
    rows = [
        {"date": "2016-11-25", "open": "09:30", "close": "13:00", "settlement_date": "x"},
        {"date": "2016-11-23", "open": "09:30", "close": "16:00"},
    ]
    out = parse_calendar(rows)
    assert [s.day for s in out] == [date(2016, 11, 23), date(2016, 11, 25)]
    assert out[1].close == time(13, 0)


@pytest.mark.parametrize(
    "rows",
    [
        {"date": "2016-11-25"},
        [{"date": "2016-11-25", "open": "0930", "close": "16:00"}],
        [{"date": "2016-11-25", "open": "09:30", "close": "25:00"}],
        [{"date": "2016-11-25", "open": "16:00", "close": "09:30"}],
        [{"date": "11/25/2016", "open": "09:30", "close": "16:00"}],
        [{"date": "2016-11-25", "open": "09:30", "close": "16:00"}] * 2,
    ],
)
def test_parse_calendar_rejects_bad_rows(rows: Any) -> None:
    with pytest.raises(CalendarDataError):
        parse_calendar(rows)


def test_fetch_sessions_skips_holiday_and_reports_coverage(fake: FakeAlpaca) -> None:
    c = fake.client()
    got = fetch_sessions(c, date(2016, 12, 30), date(2017, 1, 4))
    assert [s.day for s in got] == [date(2016, 12, 30), date(2017, 1, 3), date(2017, 1, 4)]
    snap = snapshot_from_sessions(date(2016, 12, 30), date(2017, 1, 8), got)
    assert snap.covered_end == date(2017, 1, 4)  # trailing days stay unknown


def test_alpaca_source_drives_market_calendar(fake: FakeAlpaca) -> None:
    cal = MarketCalendar(AlpacaCalendarSource(fake.client()))
    assert cal.session_on(date(2017, 1, 2)) is None
    s = cal.session_on(date(2017, 1, 3))
    assert s is not None
    assert s.open_utc == datetime(2017, 1, 3, 14, 30, tzinfo=UTC)
    assert fake.paths() == ["/v2/calendar"]


def test_alpaca_source_fails_closed_past_its_data(fake: FakeAlpaca) -> None:
    fake.calendar_max_day = date(2017, 1, 4)
    cal = MarketCalendar(AlpacaCalendarSource(fake.client()), fetch_days=10)
    with pytest.raises(CalendarDataError):
        cal.session_on(date(2017, 1, 7))


# ---------------------------------------------------------------- corporate actions
SPLIT = {
    "id": "a1",
    "symbol": "NVDA",
    "cusip": "x",
    "old_rate": 1,
    "new_rate": 10,
    "ex_date": "2024-06-10",
    "process_date": "2024-06-10",
}
DIV = {
    "id": "d1",
    "symbol": "SPY",
    "rate": 1.5,
    "special": False,
    "foreign": False,
    "ex_date": "2024-03-15",
    "process_date": "2024-03-15",
}


def test_parse_actions_splits_dividends_and_filters_symbols() -> None:
    body = {
        "corporate_actions": {
            "forward_splits": [SPLIT, {**SPLIT, "id": "a2", "symbol": "TSLA"}],
            "cash_dividends": [DIV],
            "name_changes": [{"id": "n1"}],
        },
        "next_page_token": None,
    }
    out = parse_actions(body, ["NVDA", "SPY"])
    assert {(r["id"], r["type"]) for r in out} == {("a1", "forward_split"), ("d1", "cash_dividend")}
    split = next(r for r in out if r["id"] == "a1")
    assert (split["old_rate"], split["new_rate"], split["ex_date"]) == (
        1.0,
        10.0,
        date(2024, 6, 10),
    )


@pytest.mark.parametrize(
    "row", [{**SPLIT, "new_rate": 0}, {**SPLIT, "ex_date": None}, {**SPLIT, "id": None}]
)
def test_parse_actions_rejects_bad_rows(row: dict[str, Any]) -> None:
    with pytest.raises(CorporateActionParseError):
        parse_actions({"corporate_actions": {"forward_splits": [row]}}, ["NVDA"])


def test_fetch_corporate_actions_one_query_per_year(fake: FakeAlpaca) -> None:
    fake.actions = {"forward_splits": [SPLIT], "cash_dividends": [DIV]}
    out = list(
        fetch_corporate_actions(
            fake.client(), ["NVDA", "SPY"], date(2023, 6, 1), date(2024, 12, 31)
        )
    )
    assert {r["id"] for r in out} == {"a1", "d1"}
    params = [r.url.params for r in fake.requests]
    assert [(p["start"], p["end"]) for p in params] == [
        ("2023-06-01", "2023-12-31"),
        ("2024-01-01", "2024-12-31"),
    ]
    assert params[0]["types"] == "forward_split,reverse_split,cash_dividend"


def test_fetch_corporate_actions_follows_pages() -> None:
    pages = {
        None: {"corporate_actions": {"forward_splits": [SPLIT]}, "next_page_token": "p2"},
        "p2": {"corporate_actions": {"cash_dividends": [{**DIV, "symbol": "NVDA"}]},
               "next_page_token": None},
    }  # fmt: skip

    def handler(r: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, json=pages[r.url.params.get("page_token")])

    fake = FakeAlpaca(respond=handler)
    out = list(
        fetch_corporate_actions(fake.client(), ["NVDA"], date(2024, 1, 1), date(2024, 12, 31))
    )
    assert [r["id"] for r in out] == ["a1", "d1"]
    assert len(fake.requests) == 2


def test_real_alpaca_2026_snapshot_parses() -> None:
    import json  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    path = Path(__file__).resolve().parents[1] / "fixtures" / "alpaca_calendar_2026.json"
    sessions = parse_calendar(json.loads(path.read_text())["sessions"])
    assert len(sessions) == 251
    assert [s.day for s in sessions if s.close == time(13, 0)] == [
        date(2026, 11, 27),
        date(2026, 12, 24),
    ]
