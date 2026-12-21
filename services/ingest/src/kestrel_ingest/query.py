"""DuckDB helper over the local research lake.

Views:
  bars_1m            raw regular-hours 1m bars (symbol, year from the hive path)
  sessions           Alpaca calendar sessions used by the downloader
  corporate_actions  splits and cash dividends (empty if not downloaded)
  bars_1m_split_adj  bars_1m with prices divided, and volume multiplied, by the
                     cumulative split ratio of every split with ex_date after
                     the bar's date. Dividends are NOT adjusted (prices stay
                     raw w.r.t. dividends); cash_dividends are in the table.

The connection runs with TimeZone=UTC. Regular-hours bars fall between 13:30
and 21:00 UTC, so a bar's UTC date equals its New York trading date.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa

from kestrel_ingest.corporate_actions import ACTION_SCHEMA

__all__ = ["connect", "query"]


def _lit(path: Path) -> str:
    # Paths are ours (not user/web input); still quote safely for SQL.
    return "'" + str(path).replace("'", "''") + "'"


def connect(root: Path) -> duckdb.DuckDBPyConnection:
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")
    bars_glob = root / "bars_1m" / "symbol=*" / "year=*" / "*.parquet"
    if not list(root.glob("bars_1m/symbol=*/year=*/*.parquet")):
        raise FileNotFoundError(f"no bar partitions under {root}")
    # Paths are ours, quoted by _lit; duckdb cannot bind a table function's path.
    bars_sql = (
        "CREATE VIEW bars_1m AS SELECT symbol, year, ts, open, high, low, close, volume, "  # noqa: S608
        "trade_count, vwap FROM read_parquet("
        f"{_lit(bars_glob)}, hive_partitioning = true, "
        "hive_types = {'symbol': VARCHAR, 'year': INTEGER})"
    )
    con.execute(bars_sql)
    sessions = root / "calendar" / "sessions.parquet"
    if sessions.exists():
        con.execute(f"CREATE VIEW sessions AS SELECT * FROM read_parquet({_lit(sessions)})")  # noqa: S608
    actions = root / "corporate_actions" / "actions.parquet"
    if actions.exists():
        sql = f"CREATE VIEW corporate_actions AS SELECT * FROM read_parquet({_lit(actions)})"  # noqa: S608
        con.execute(sql)
    else:
        con.register("_empty_actions", ACTION_SCHEMA.empty_table())
        con.execute("CREATE VIEW corporate_actions AS SELECT * FROM _empty_actions")
    con.execute(
        """
        CREATE VIEW split_events AS
        SELECT symbol, ex_date, new_rate / old_rate AS ratio
        FROM corporate_actions
        WHERE type IN ('forward_split', 'reverse_split')
        """
    )
    con.execute(
        """
        CREATE VIEW bars_1m_split_adj AS
        WITH f AS (
            SELECT b.symbol, b.ts,
                   coalesce((SELECT product(s.ratio) FROM split_events s
                             WHERE s.symbol = b.symbol
                               AND s.ex_date > CAST(b.ts AS DATE)), 1.0) AS split_ratio
            FROM bars_1m b
        )
        SELECT b.symbol, b.year, b.ts,
               b.open / f.split_ratio AS open,
               b.high / f.split_ratio AS high,
               b.low / f.split_ratio AS low,
               b.close / f.split_ratio AS close,
               CAST(round(b.volume * f.split_ratio) AS BIGINT) AS volume,
               b.trade_count,
               b.vwap / f.split_ratio AS vwap,
               f.split_ratio
        FROM bars_1m b JOIN f USING (symbol, ts)
        """
    )
    return con


def query(root: Path, sql: str, params: list[Any] | None = None) -> pa.Table:
    """Run one read-only query against the lake views and return an Arrow table."""
    con = connect(root)
    try:
        return con.sql(sql, params=params or None).to_arrow_table()
    finally:
        con.close()
