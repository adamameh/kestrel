"""Per-symbol data-quality report over the lake (counts only, nothing imputed).

Checks: UTC timestamps, minute alignment, duplicate timestamps, OHLC sanity,
zero-volume bars, flat bars (O=H=L=C), bars outside calendar sessions, sessions
with no bars, bar days the calendar says are closed, missing minutes inside
sessions (gaps), early-close sessions vs. the last bar seen, and the counts the
downloader dropped (extended hours, closed days).

A 1m bar is only produced when a trade prints, so missing minutes are expected
in thin periods. They are reported, never filled.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Final

import duckdb
import pyarrow.parquet as pq

from kestrel_ingest.lake import Manifest, atomic_write_bytes
from kestrel_ingest.query import connect

__all__ = ["build_report", "write_reports"]

_LIST_CAP: Final = 50  # cap example lists; counts are always complete


def _one(con: duckdb.DuckDBPyConnection, sql: str, params: list[Any]) -> Any:
    row = con.execute(sql, params).fetchone()
    return None if row is None else (row[0] if len(row) == 1 else row)


def _rows(con: duckdb.DuckDBPyConnection, sql: str, params: list[Any]) -> list[tuple[Any, ...]]:
    return [tuple(r) for r in con.execute(sql, params).fetchall()]


def _ts_types_are_utc(root: Path, symbol: str) -> bool:
    files = sorted(root.glob(f"bars_1m/symbol={symbol}/year=*/*.parquet"))
    for f in files:
        t = pq.read_schema(f).field("ts").type
        if getattr(t, "tz", None) != "UTC":
            return False
    return bool(files)


def build_report(root: Path, symbol: str, con: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    p = [symbol]
    con.execute("CREATE OR REPLACE TEMP TABLE b AS SELECT * FROM bars_1m WHERE symbol = ?", p)
    rows = _one(con, "SELECT count(*) FROM b", [])
    r: dict[str, Any] = {"symbol": symbol, "rows": rows}
    if not rows:
        return r
    first, last = _one(con, "SELECT min(ts), max(ts) FROM b", [])
    r["first_ts"] = first.isoformat()
    r["last_ts"] = last.isoformat()
    r["timestamps_utc"] = _ts_types_are_utc(root, symbol)
    r["non_minute_aligned"] = _one(
        con, "SELECT count(*) FROM b WHERE date_trunc('minute', ts) <> ts", []
    )
    r["duplicate_ts"] = _one(con, "SELECT count(*) - count(DISTINCT ts) FROM b", [])
    r["ohlc_violations"] = _one(
        con,
        "SELECT count(*) FROM b WHERE low > least(open, close) OR high < greatest(open, close) "
        "OR low > high OR least(open, high, low, close) <= 0 OR volume < 0",
        [],
    )
    r["zero_volume_bars"] = _one(con, "SELECT count(*) FROM b WHERE volume = 0", [])
    r["flat_ohlc_bars"] = _one(
        con, "SELECT count(*) FROM b WHERE open = high AND high = low AND low = close", []
    )
    r["flat_ohlc_and_zero_volume_bars"] = _one(
        con,
        "SELECT count(*) FROM b WHERE open = high AND high = low AND low = close AND volume = 0",
        [],
    )

    # Sessions within the symbol's span (by trading date).
    con.execute(
        "CREATE OR REPLACE TEMP TABLE s AS SELECT * FROM sessions "
        "WHERE day BETWEEN CAST(? AS DATE) AND CAST(? AS DATE)",
        [first, last],
    )
    r["bars_outside_session"] = _one(
        con,
        "SELECT count(*) FROM b LEFT JOIN s ON s.day = CAST(b.ts AS DATE) "
        "WHERE s.day IS NULL OR b.ts < s.open_utc OR b.ts >= s.close_utc",
        [],
    )
    bar_days_closed = _rows(
        con,
        "SELECT DISTINCT CAST(b.ts AS DATE) d FROM b LEFT JOIN s ON s.day = CAST(b.ts AS DATE) "
        "WHERE s.day IS NULL ORDER BY d",
        [],
    )
    r["bar_days_not_in_calendar"] = len(bar_days_closed)
    r["bar_days_not_in_calendar_examples"] = [str(x[0]) for x in bar_days_closed[:_LIST_CAP]]

    per_session = """
        SELECT s.day, s.open_utc, s.close_utc, s.close_local,
               CAST(epoch(s.close_utc - s.open_utc) / 60 AS BIGINT) AS expected,
               count(b.ts) AS present, max(b.ts) AS last_bar
        FROM s LEFT JOIN b ON b.ts >= s.open_utc AND b.ts < s.close_utc
        GROUP BY ALL
    """
    con.execute(f"CREATE OR REPLACE TEMP TABLE ps AS {per_session}")
    r["sessions_in_span"] = _one(con, "SELECT count(*) FROM ps", [])
    missing = _rows(con, "SELECT day FROM ps WHERE present = 0 ORDER BY day", [])
    r["sessions_without_bars"] = len(missing)
    r["sessions_without_bars_examples"] = [str(x[0]) for x in missing[:_LIST_CAP]]
    r["expected_session_minutes"] = _one(con, "SELECT sum(expected) FROM ps", [])
    r["missing_session_minutes"] = _one(con, "SELECT sum(expected - present) FROM ps", [])
    r["sessions_with_any_missing_minute"] = _one(
        con, "SELECT count(*) FROM ps WHERE present < expected", []
    )

    early = _rows(
        con,
        "SELECT day, close_local, last_bar, close_utc FROM ps "
        "WHERE close_local <> '16:00' ORDER BY day",
        [],
    )
    r["early_close_sessions"] = [str(x[0]) for x in early]
    # Last bar more than 5 minutes before the calendar close suggests a mismatch
    # (or a quiet close); reported for review, on every session.
    late_gaps = _rows(
        con,
        "SELECT day, close_local, last_bar FROM ps WHERE present > 0 "
        "AND last_bar < close_utc - INTERVAL 6 MINUTE ORDER BY day",
        [],
    )
    r["sessions_last_bar_over_5m_before_close"] = len(late_gaps)
    r["sessions_last_bar_over_5m_before_close_examples"] = [
        {"day": str(d), "calendar_close": c, "last_bar": lb.isoformat()}
        for d, c, lb in late_gaps[:_LIST_CAP]
    ]

    # Interior gaps, plus missing minutes right after the open / before the close.
    gaps = _rows(
        con,
        """
        WITH x AS (
            SELECT s.day, b.ts,
                   lag(b.ts) OVER (PARTITION BY s.day ORDER BY b.ts) AS prev
            FROM b JOIN s ON b.ts >= s.open_utc AND b.ts < s.close_utc
        ),
        interior AS (
            SELECT day, prev AS after_ts, ts AS before_ts,
                   CAST(epoch(ts - prev) / 60 AS BIGINT) - 1 AS missing
            FROM x WHERE prev IS NOT NULL AND ts - prev > INTERVAL 1 MINUTE
        ),
        edges AS (
            SELECT day, open_utc - INTERVAL 1 MINUTE AS after_ts, first_bar AS before_ts,
                   CAST(epoch(first_bar - open_utc) / 60 AS BIGINT) AS missing
            FROM (SELECT ps.day, ps.open_utc, min(b.ts) AS first_bar FROM ps
                  JOIN b ON b.ts >= ps.open_utc AND b.ts < ps.close_utc GROUP BY ALL)
            WHERE first_bar > open_utc
            UNION ALL
            SELECT day, last_bar AS after_ts, close_utc AS before_ts,
                   CAST(epoch(close_utc - last_bar) / 60 AS BIGINT) - 1 AS missing
            FROM ps WHERE present > 0 AND last_bar < close_utc - INTERVAL 1 MINUTE
        )
        SELECT day, after_ts, before_ts, missing FROM (
            SELECT * FROM interior UNION ALL SELECT * FROM edges
        ) ORDER BY missing DESC, day LIMIT 20
        """,
        [],
    )
    r["longest_intraday_gaps"] = [
        {"day": str(d), "after": a.isoformat(), "before": b.isoformat(), "missing_minutes": m}
        for d, a, b, m in gaps
    ]

    m_path = Manifest.path(root)
    if m_path.exists():
        man = json.loads(m_path.read_text())
        recs = {k: v for k, v in man["chunks"].items() if k.startswith(f"{symbol}/")}
        r["feed"] = man["feed"]
        r["adjustment"] = man["adjustment"]
        r["session_filter"] = man["session_filter"]
        r["downloader_dropped_outside_session"] = sum(
            v["dropped_outside_session"] for v in recs.values()
        )
        r["downloader_dropped_closed_day"] = sum(v["dropped_closed_day"] for v in recs.values())
        # Bars Alpaca returned on days the calendar says were closed (dropped).
        r["downloader_closed_day_detail"] = {
            d: info for v in recs.values() for d, info in sorted(v.get("closed_days", {}).items())
        }
        r["incomplete_years"] = sorted(k for k, v in recs.items() if not v["complete"])
    return r


def _markdown(r: dict[str, Any]) -> str:
    keys = [k for k, v in r.items() if not isinstance(v, list | dict)]
    lines = [f"# Data quality: {r['symbol']}", ""]
    lines += [f"- {k}: {r[k]}" for k in keys if k != "symbol"]
    lines += ["", "Longest intraday gaps (minutes missing):"]
    lines += [
        f"- {g['day']}: {g['missing_minutes']} after {g['after']}"
        for g in r.get("longest_intraday_gaps", [])
    ] or ["- none"]
    return "\n".join(lines) + "\n"


def write_reports(root: Path, symbols: list[str]) -> list[dict[str, Any]]:
    con = connect(root)
    out = []
    try:
        for sym in symbols:
            rep = build_report(root, sym, con)
            out.append(rep)
            d = root / "reports"
            atomic_write_bytes(
                d / f"{sym}.json", (json.dumps(rep, indent=2, default=str) + "\n").encode()
            )
            atomic_write_bytes(d / f"{sym}.md", _markdown(rep).encode())
    finally:
        con.close()
    return out
