"""Lake writes, DuckDB read-back, split-adjusted view, and the data-quality report."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest
from tests.ingest.fakes import et

from kestrel_core.market_calendar import SessionSpec
from kestrel_ingest.bars import BAR_SCHEMA, rows_to_table
from kestrel_ingest.lake import LakeError, write_actions, write_partition, write_sessions
from kestrel_ingest.quality import write_reports
from kestrel_ingest.query import connect, query


def bar(t: datetime, price: float = 100.0, volume: int = 10, flat: bool = False) -> dict[str, Any]:
    if flat:
        return {"ts": t, "open": price, "high": price, "low": price, "close": price,
                "volume": volume, "trade_count": 1, "vwap": price}  # fmt: skip
    return {"ts": t, "open": price, "high": price + 1, "low": price - 1, "close": price,
            "volume": volume, "trade_count": 3, "vwap": price}  # fmt: skip


def session_bars(d: date, close: time = time(16, 0), price: float = 100.0) -> list[dict[str, Any]]:
    out, t = [], et(d, 9, 30)
    while t < et(d, close.hour, close.minute):
        out.append(bar(t, price))
        t += timedelta(minutes=1)
    return out


def test_write_partition_merges_and_dedupes(tmp_path: Path) -> None:
    d = date(2016, 1, 4)
    rows = session_bars(d)
    write_partition(tmp_path, "SPY", 2016, rows_to_table(rows[:200]))
    # Overlapping second write with corrected prices for the overlap.
    n, _ = write_partition(
        tmp_path, "SPY", 2016, rows_to_table([{**r, "close": 1.0} for r in rows[100:]])
    )
    assert n == 390
    t = query(
        tmp_path,
        "SELECT count(*) n, count(DISTINCT ts) u, sum(CASE WHEN close = 1.0 THEN 1 END) c "
        "FROM bars_1m",
    ).to_pylist()[0]
    assert t == {"n": 390, "u": 390, "c": 290}  # newest fetch wins on overlap
    ts = query(tmp_path, "SELECT ts FROM bars_1m ORDER BY ts").column("ts").to_pylist()
    assert ts == sorted(ts)


def test_write_partition_rejects_wrong_schema(tmp_path: Path) -> None:
    with pytest.raises(LakeError):
        write_partition(tmp_path, "SPY", 2016, pa.table({"ts": [1]}))
    with pytest.raises(ValueError, match="symbol"):
        write_partition(tmp_path, "../x", 2016, BAR_SCHEMA.empty_table())


def test_duckdb_reads_parquet_back_with_hive_columns(tmp_path: Path) -> None:
    write_partition(tmp_path, "SPY", 2016, rows_to_table(session_bars(date(2016, 1, 4))))
    write_partition(tmp_path, "QQQ", 2017, rows_to_table(session_bars(date(2017, 1, 3))))
    t = query(tmp_path, "SELECT symbol, year, count(*) n FROM bars_1m GROUP BY ALL ORDER BY 1")
    assert t.to_pylist() == [
        {"symbol": "QQQ", "year": 2017, "n": 390},
        {"symbol": "SPY", "year": 2016, "n": 390},
    ]
    first = query(tmp_path, "SELECT ts FROM bars_1m WHERE symbol = ? ORDER BY ts LIMIT 1", ["SPY"])
    assert first.column("ts")[0].as_py() == datetime(2016, 1, 4, 14, 30, tzinfo=UTC)


def test_query_without_partitions_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        connect(tmp_path)


def test_split_adjusted_view(tmp_path: Path) -> None:
    before, after = date(2024, 6, 7), date(2024, 6, 10)
    rows = [bar(et(before, 15, 59), price=1200.0, volume=1000), bar(et(after, 9, 30), price=121.0)]
    write_partition(tmp_path, "NVDA", 2024, rows_to_table(rows))
    write_actions(
        tmp_path,
        [{"id": "s1", "symbol": "NVDA", "type": "forward_split", "ex_date": after,
          "process_date": after, "old_rate": 1.0, "new_rate": 10.0, "cash_rate": None,
          "special": None},
         {"id": "d1", "symbol": "NVDA", "type": "cash_dividend", "ex_date": after,
          "process_date": after, "old_rate": None, "new_rate": None, "cash_rate": 0.01,
          "special": False}],
    )  # fmt: skip
    t = query(
        tmp_path, "SELECT close, volume, split_ratio FROM bars_1m_split_adj ORDER BY ts"
    ).to_pylist()
    assert t[0] == {"close": pytest.approx(120.0), "volume": 10_000, "split_ratio": 10.0}
    assert t[1] == {"close": pytest.approx(121.0), "volume": 10, "split_ratio": 1.0}
    raw = query(tmp_path, "SELECT close FROM bars_1m ORDER BY ts").column("close").to_pylist()
    assert raw == [1200.0, 121.0]


def test_split_view_without_actions_is_identity(tmp_path: Path) -> None:
    write_partition(tmp_path, "SPY", 2016, rows_to_table(session_bars(date(2016, 1, 4))[:3]))
    t = query(tmp_path, "SELECT DISTINCT split_ratio FROM bars_1m_split_adj")
    assert t.to_pylist() == [{"split_ratio": 1.0}]


def _quality_lake(root: Path) -> None:
    d1, d2, d3, early = (
        date(2016, 11, 21),
        date(2016, 11, 22),
        date(2016, 11, 23),
        date(2016, 11, 25),
    )
    sessions = [SessionSpec(d, time(9, 30), time(16, 0)) for d in (d1, d2, d3)]
    sessions.append(SessionSpec(early, time(9, 30), time(13, 0)))
    write_sessions(root, sessions)
    rows = session_bars(d1)
    rows[10] = bar(rows[10]["ts"], volume=0)  # zero volume
    rows[11] = bar(rows[11]["ts"], flat=True)  # O=H=L=C
    rows[12] = bar(rows[12]["ts"], volume=0, flat=True)  # both
    del rows[100:105]  # 5-minute gap
    # d2: no bars at all (missing session). d3: full. early close: stops at 12:50.
    rows += session_bars(d3)
    rows += [r for r in session_bars(early, time(13, 0)) if r["ts"] < et(early, 12, 50)]
    write_partition(root, "SPY", 2016, rows_to_table(rows))


def test_quality_report_counts(tmp_path: Path) -> None:
    _quality_lake(tmp_path)
    [r] = write_reports(tmp_path, ["SPY"])
    assert r["timestamps_utc"] is True
    assert r["duplicate_ts"] == 0
    assert r["non_minute_aligned"] == 0
    assert r["ohlc_violations"] == 0
    assert r["zero_volume_bars"] == 2
    assert r["flat_ohlc_bars"] == 2
    assert r["flat_ohlc_and_zero_volume_bars"] == 1
    assert r["bars_outside_session"] == 0
    assert r["bar_days_not_in_calendar"] == 0
    assert r["sessions_in_span"] == 4
    assert r["sessions_without_bars"] == 1
    assert r["sessions_without_bars_examples"] == ["2016-11-22"]
    assert r["early_close_sessions"] == ["2016-11-25"]
    assert r["expected_session_minutes"] == 3 * 390 + 210
    assert r["missing_session_minutes"] == 5 + 390 + 10
    assert r["sessions_with_any_missing_minute"] == 3
    gaps = [(g["day"], g["missing_minutes"]) for g in r["longest_intraday_gaps"]]
    assert gaps == [("2016-11-25", 10), ("2016-11-21", 5)]  # close edge, then interior
    assert r["sessions_last_bar_over_5m_before_close"] == 1
    assert r["sessions_last_bar_over_5m_before_close_examples"][0]["day"] == "2016-11-25"
    saved = json.loads((tmp_path / "reports" / "SPY.json").read_text())
    assert saved["zero_volume_bars"] == 2
    assert (tmp_path / "reports" / "SPY.md").read_text().startswith("# Data quality: SPY")


def test_quality_flags_bars_on_closed_days_and_bad_ohlc(tmp_path: Path) -> None:
    d, hol = date(2016, 11, 23), date(2016, 11, 24)
    write_sessions(tmp_path, [SessionSpec(d, time(9, 30), time(16, 0))])
    bad = {**bar(et(d, 10, 0)), "low": 200.0}
    write_partition(
        tmp_path, "SPY", 2016, rows_to_table([bad, bar(et(d, 10, 1)), bar(et(hol, 10, 0))])
    )
    [r] = write_reports(tmp_path, ["SPY"])
    assert r["ohlc_violations"] == 1
    assert r["bar_days_not_in_calendar"] == 1
    assert r["bar_days_not_in_calendar_examples"] == ["2016-11-24"]
    assert r["bars_outside_session"] == 1


def test_sessions_merge_and_conflicts_raise(tmp_path: Path) -> None:
    a = SessionSpec(date(2016, 1, 4), time(9, 30), time(16, 0))
    b = SessionSpec(date(2016, 1, 5), time(9, 30), time(16, 0))
    write_sessions(tmp_path, [a])
    write_sessions(tmp_path, [b])
    write_sessions(tmp_path, [a])  # same value again: fine
    from kestrel_ingest.lake import read_sessions  # noqa: PLC0415

    assert read_sessions(tmp_path) == [a, b]
    with pytest.raises(LakeError, match="changed"):
        write_sessions(tmp_path, [SessionSpec(a.day, time(9, 30), time(13, 0))])


def test_actions_merge_keeps_older_rows(tmp_path: Path) -> None:
    def split(i: str, d: date) -> dict[str, Any]:
        return {"id": i, "symbol": "NVDA", "type": "forward_split", "ex_date": d,
                "process_date": d, "old_rate": 1.0, "new_rate": 4.0, "cash_rate": None,
                "special": None}  # fmt: skip

    write_actions(tmp_path, [split("s2021", date(2021, 7, 20))])
    assert write_actions(tmp_path, [split("s2024", date(2024, 6, 10))]) == 2
