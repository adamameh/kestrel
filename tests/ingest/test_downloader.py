"""Downloader end to end against the fake: regular hours, resumable, idempotent."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pyarrow.parquet as pq
import pytest
from tests.ingest.fakes import FakeAlpaca, weekday_sessions

from kestrel_core.errors import CalendarDataError
from kestrel_ingest.alpaca_http import RequestBudgetExceeded
from kestrel_ingest.downloader import (
    Chunk,
    estimate_requests,
    last_complete_day,
    plan_chunks,
    run_download,
)
from kestrel_ingest.lake import LakeError, Manifest, partition_path
from kestrel_ingest.query import query

START, END = date(2016, 12, 28), date(2017, 1, 4)
NOW = datetime(2017, 1, 5, 12, tzinfo=UTC)
LATER = datetime(2017, 4, 1, tzinfo=UTC)


def _run(fake: FakeAlpaca, root: Path, **kw: object) -> object:
    client = kw.pop("client", None) or fake.client()
    return run_download(
        client,  # type: ignore[arg-type]
        root,
        symbols=kw.pop("symbols", ["TLT", "QQQ"]),  # type: ignore[arg-type]
        start=START,
        end=END,
        feed=kw.pop("feed", "sip"),  # type: ignore[arg-type]
        now=lambda: NOW,
        git_sha="abc123",
        **kw,  # type: ignore[arg-type]
    )


def test_download_keeps_regular_hours_only(fake: FakeAlpaca, tmp_path: Path) -> None:
    s = _run(fake, tmp_path)
    # 5 sessions (Dec 28,29,30; Jan 3,4) x 390 minutes per symbol.
    t = query(tmp_path, "SELECT symbol, count(*) n FROM bars_1m GROUP BY 1 ORDER BY 1")
    assert t.to_pylist() == [{"symbol": "QQQ", "n": 1950}, {"symbol": "TLT", "n": 1950}]
    lo_hi = query(
        tmp_path,
        "SELECT min(strftime(ts AT TIME ZONE 'America/New_York', '%H:%M')) lo, "
        "max(strftime(ts AT TIME ZONE 'America/New_York', '%H:%M')) hi FROM bars_1m",
    ).to_pylist()[0]
    assert lo_hi == {"lo": "09:30", "hi": "15:59"}
    # Holiday Jan 2 had bars in the fake: all dropped and counted.
    assert s.stats.dropped_closed_day == 2 * 540  # type: ignore[attr-defined]
    assert s.stats.dropped_outside_session == 2 * 5 * 150  # type: ignore[attr-defined]


def test_partitions_are_symbol_year_and_utc(fake: FakeAlpaca, tmp_path: Path) -> None:
    _run(fake, tmp_path)
    p16, p17 = partition_path(tmp_path, "TLT", 2016), partition_path(tmp_path, "TLT", 2017)
    assert p16.exists()
    assert p17.exists()
    schema = pq.read_schema(p16)
    assert str(schema.field("ts").type) == "timestamp[us, tz=UTC]"
    assert "symbol" not in schema.names
    assert "year" not in schema.names


def test_manifest_marks_past_years_complete(fake: FakeAlpaca, tmp_path: Path) -> None:
    _run(fake, tmp_path)
    m = json.loads(Manifest.path(tmp_path).read_text())
    assert m["feed"] == "sip"
    assert m["adjustment"] == "raw"
    assert m["session_filter"] == "regular"
    assert m["git_sha"] == "abc123"
    assert m["chunks"]["TLT/2016"]["complete"] is True
    assert m["chunks"]["TLT/2017"]["complete"] is False
    assert m["chunks"]["TLT/2016"]["rows"] == 3 * 390
    assert len(m["chunks"]["TLT/2016"]["sha256"]) == 64


def test_rerun_is_idempotent_and_skips_complete_years(fake: FakeAlpaca, tmp_path: Path) -> None:
    _run(fake, tmp_path)
    first = query(tmp_path, "SELECT symbol, ts, close FROM bars_1m ORDER BY 1, 2").to_pylist()
    fake.requests.clear()
    s = _run(fake, tmp_path)
    again = query(tmp_path, "SELECT symbol, ts, close FROM bars_1m ORDER BY 1, 2").to_pylist()
    assert again == first
    dupes = query(tmp_path, "SELECT count(*) - count(DISTINCT (symbol, ts)) d FROM bars_1m")
    assert dupes.to_pylist() == [{"d": 0}]
    assert sorted(s.chunks_skipped) == ["QQQ/2016", "TLT/2016"]  # type: ignore[attr-defined]
    bar_starts = [r.url.params["start"] for r in fake.requests if r.url.path == "/v2/stocks/bars"]
    assert all(x.startswith("2017-") for x in bar_starts)


def test_budget_stop_keeps_finished_chunks_and_resumes(fake: FakeAlpaca, tmp_path: Path) -> None:
    fake.page_size = 300
    # 1 calendar + TLT/2016 (3 days x 540 bars = 6 pages) + 1 page of TLT/2017.
    with pytest.raises(RequestBudgetExceeded):
        _run(fake, tmp_path, client=fake.client(max_requests=8), with_actions=False)
    m = Manifest.load_or_new(tmp_path, "sip")
    assert set(m.chunks) == {"TLT/2016"}
    assert not partition_path(tmp_path, "TLT", 2017).exists()
    _run(fake, tmp_path, with_actions=False)
    m = Manifest.load_or_new(tmp_path, "sip")
    assert set(m.chunks) == {"TLT/2016", "TLT/2017", "QQQ/2016", "QQQ/2017"}


def test_feed_mismatch_is_refused(fake: FakeAlpaca, tmp_path: Path) -> None:
    _run(fake, tmp_path, symbols=["TLT"])
    with pytest.raises(LakeError, match="mix"):
        _run(fake, tmp_path, symbols=["TLT"], feed="iex")


def test_calendar_gap_fails_closed_before_any_bar_request(fake: FakeAlpaca, tmp_path: Path) -> None:
    fake.calendar_max_day = date(2017, 1, 3)
    with pytest.raises(CalendarDataError):
        _run(fake, tmp_path)
    assert "/v2/stocks/bars" not in fake.paths()


def test_corporate_actions_written(fake: FakeAlpaca, tmp_path: Path) -> None:
    fake.actions = {
        "forward_splits": [
            {"id": "s1", "symbol": "TLT", "old_rate": 1, "new_rate": 2, "ex_date": "2017-01-04"}
        ]
    }
    s = _run(fake, tmp_path)
    assert s.actions == 1  # type: ignore[attr-defined]
    assert query(tmp_path, "SELECT id FROM corporate_actions").to_pylist() == [{"id": "s1"}]


def test_only_allowlisted_paths_were_called(fake: FakeAlpaca, tmp_path: Path) -> None:
    _run(fake, tmp_path)
    assert set(fake.paths()) == {"/v2/calendar", "/v2/stocks/bars", "/v1/corporate-actions"}
    assert {r.method for r in fake.requests} == {"GET"}


def test_start_before_2016_is_refused(fake: FakeAlpaca, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="2016"):
        run_download(
            fake.client(),
            tmp_path,
            symbols=["TLT"],
            start=date(2015, 12, 31),
            end=END,
            feed="sip",
            now=lambda: NOW,
        )


def test_plan_and_estimate() -> None:
    m = Manifest(feed="sip")
    chunks, skipped = plan_chunks(m, ["TLT"], date(2016, 1, 1), date(2017, 3, 1))
    assert chunks == [
        Chunk("TLT", 2016, date(2016, 1, 1), date(2016, 12, 31)),
        Chunk("TLT", 2017, date(2017, 1, 1), date(2017, 3, 1)),
    ]
    assert skipped == []
    # 2016 has 261 weekdays -> ceil(261*960/10000)=26; Jan-Feb 2017 + Mar 1 -> 43 -> 5.
    assert estimate_requests(chunks, date(2016, 1, 1), date(2017, 3, 1), actions=True) == (
        26 + 5 + 1 + 2
    )


def test_last_complete_day_is_yesterday_in_new_york() -> None:
    # 03:00 UTC on Jan 5 is still Jan 4 in New York.
    assert last_complete_day(datetime(2017, 1, 5, 3, tzinfo=UTC)) == date(2017, 1, 3)


def test_weekend_end_date_is_covered(fake: FakeAlpaca, tmp_path: Path) -> None:
    # Sunday end: the last session (Fri) is before `end`; a later session proves coverage.
    run_download(
        fake.client(),
        tmp_path,
        symbols=["TLT"],
        start=date(2017, 1, 3),
        end=date(2017, 1, 8),
        feed="sip",
        now=lambda: LATER,
        with_actions=False,
    )
    n = query(tmp_path, "SELECT count(*) n FROM bars_1m").to_pylist()
    assert n == [{"n": 4 * 390}]  # Tue-Fri


def test_holiday_end_date_is_covered(fake: FakeAlpaca, tmp_path: Path) -> None:
    run_download(
        fake.client(),
        tmp_path,
        symbols=["TLT"],
        start=date(2016, 12, 29),
        end=date(2017, 1, 2),
        feed="sip",
        now=lambda: NOW,
        with_actions=False,
    )
    assert query(tmp_path, "SELECT count(*) n FROM bars_1m").to_pylist() == [{"n": 2 * 390}]


def test_dst_change_moves_the_utc_open(tmp_path: Path) -> None:
    # DST began Sun 2017-03-12: open is 14:30 UTC before, 13:30 UTC after.
    fake = FakeAlpaca(sessions=weekday_sessions(date(2017, 3, 1), date(2017, 3, 31), set()))
    run_download(
        fake.client(),
        tmp_path,
        symbols=["TLT"],
        start=date(2017, 3, 10),
        end=date(2017, 3, 13),
        feed="sip",
        now=lambda: LATER,
        with_actions=False,
    )
    t = query(
        tmp_path,
        "SELECT CAST(ts AS DATE) d, strftime(min(ts), '%H:%M') o, strftime(max(ts), '%H:%M') c, "
        "count(*) n FROM bars_1m GROUP BY 1 ORDER BY 1",
    ).to_pylist()
    assert t == [
        {"d": date(2017, 3, 10), "o": "14:30", "c": "20:59", "n": 390},
        {"d": date(2017, 3, 13), "o": "13:30", "c": "19:59", "n": 390},
    ]


def test_narrower_rerun_keeps_calendar_and_actions(fake: FakeAlpaca, tmp_path: Path) -> None:
    fake.actions = {
        "forward_splits": [
            {"id": "s1", "symbol": "TLT", "old_rate": 1, "new_rate": 2, "ex_date": "2016-12-29"}
        ]
    }
    _run(fake, tmp_path, symbols=["TLT"])
    run_download(
        fake.client(),
        tmp_path,
        symbols=["TLT"],
        start=date(2017, 1, 3),
        end=END,
        feed="sip",
        now=lambda: NOW,
    )
    assert query(tmp_path, "SELECT id FROM corporate_actions").to_pylist() == [{"id": "s1"}]
    days = query(tmp_path, "SELECT min(day) d FROM sessions").to_pylist()
    assert days == [{"d": date(2016, 12, 28)}]


def test_default_universe() -> None:
    from kestrel_ingest.downloader import DEFAULT_SYMBOLS  # noqa: PLC0415

    assert DEFAULT_SYMBOLS == ("QQQ", "TLT", "GLD", "XLE")


def test_closed_day_bars_are_recorded_by_date(fake: FakeAlpaca, tmp_path: Path) -> None:
    _run(fake, tmp_path, symbols=["TLT"], with_actions=False)
    rec = Manifest.load_or_new(tmp_path, "sip").chunks["TLT/2017"]
    # The fake serves 08:00-17:00 ET bars on the 2017-01-02 holiday, volume 100..639.
    assert rec.closed_days == {
        "2017-01-02": {
            "bars": 540,
            "volume": sum(range(100, 640)),
            "first": "08:00",
            "last": "16:59",
        }
    }
    assert rec.dropped_closed_day == 540
    assert Manifest.load_or_new(tmp_path, "sip").chunks["TLT/2016"].closed_days == {}


def test_old_manifest_without_closed_days_still_loads(tmp_path: Path) -> None:
    old = {
        "version": 1, "feed": "sip", "adjustment": "raw", "session_filter": "regular",
        "git_sha": None,
        "chunks": {"TLT/2016": {"fetched_through": "2016-12-31", "complete": True, "rows": 1,
                                "sha256": "x", "requests": 1, "dropped_outside_session": 0,
                                "dropped_closed_day": 3, "fetched_at": "t"}},
    }  # fmt: skip
    Manifest.path(tmp_path).write_text(json.dumps(old))
    m = Manifest.load_or_new(tmp_path, "sip")
    assert m.chunks["TLT/2016"].closed_days == {}
    assert m.is_complete("TLT", 2016)


def test_quality_report_lists_closed_day_detail(fake: FakeAlpaca, tmp_path: Path) -> None:
    from kestrel_ingest.quality import write_reports  # noqa: PLC0415

    _run(fake, tmp_path, symbols=["TLT"], with_actions=False)
    [r] = write_reports(tmp_path, ["TLT"])
    assert list(r["downloader_closed_day_detail"]) == ["2017-01-02"]
    assert r["downloader_closed_day_detail"]["2017-01-02"]["bars"] == 540


def test_same_day_request_stays_clear_of_the_recent_sip_window(
    fake: FakeAlpaca, tmp_path: Path
) -> None:
    """The free plan refuses SIP queries touching the last 15 minutes."""
    now = datetime(2017, 1, 4, 21, 20, tzinfo=UTC)  # 20 minutes after the close
    run_download(fake.client(), tmp_path, symbols=["TLT"], start=END, end=END, feed="sip",
                 now=lambda: now, with_actions=False)  # fmt: skip
    ends = [r.url.params["end"] for r in fake.requests if r.url.path.endswith("/bars")]
    assert set(ends) == {"2017-01-04T21:04:00Z"}
    t = query(tmp_path, "SELECT count(*) n FROM bars_1m").to_pylist()
    assert t == [{"n": 390}]  # the whole session is still there


def test_a_year_that_has_not_finished_is_never_complete(tmp_path: Path) -> None:
    """Asking for the rest of 2017 on Dec 27 must not stop later runs fetching it."""
    fake = FakeAlpaca(sessions=weekday_sessions(date(2017, 12, 26), date(2018, 1, 12), set()))
    early, later = datetime(2017, 12, 27, 22, tzinfo=UTC), datetime(2018, 1, 5, tzinfo=UTC)

    def go(now: datetime) -> Manifest:
        run_download(fake.client(), tmp_path, symbols=["TLT"], start=date(2017, 12, 26),
                     end=date(2017, 12, 31), feed="sip", now=lambda: now,
                     with_actions=False)  # fmt: skip
        return Manifest.load_or_new(tmp_path, "sip")

    m = go(early)
    assert not m.is_complete("TLT", 2017)
    assert m.chunks[Manifest.key("TLT", 2017)].fetched_through == "2017-12-27"
    assert go(later).is_complete("TLT", 2017)


def test_actions_are_asked_for_past_the_end_and_kept_by_ex_date(
    fake: FakeAlpaca, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Works whichever date Alpaca filters on: here it returns everything it has."""
    dates = (date(2016, 12, 1), date(2017, 1, 4), date(2017, 1, 20))
    rows: list[dict[str, object]] = [
        {"id": f"d{i}", "symbol": "TLT", "type": "cash_dividend", "ex_date": d,
         "process_date": date(2017, 1, 30), "old_rate": None, "new_rate": None,
         "cash_rate": 0.2, "special": None}
        for i, d in enumerate(dates)
    ]  # fmt: skip
    asked: list[date] = []

    def fetch(_c: object, _s: object, _start: date, end: date) -> list[dict[str, object]]:
        asked.append(end)
        return rows

    monkeypatch.setattr("kestrel_ingest.downloader.fetch_corporate_actions", fetch)
    end = date(2017, 1, 5)
    run_download(fake.client(), tmp_path, symbols=["TLT"], start=date(2017, 1, 3), end=end,
                 feed="sip", now=lambda: LATER)  # fmt: skip
    assert asked == [end + timedelta(days=45)]
    assert query(tmp_path, "SELECT id FROM corporate_actions").to_pylist() == [{"id": "d1"}]
