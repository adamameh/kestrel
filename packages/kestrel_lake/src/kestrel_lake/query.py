"""DuckDB helper over the local research lake.

Views:
  bars_1m            raw regular-hours 1m bars (symbol, year from the hive path)
  sessions           Alpaca calendar sessions used by the downloader
  corporate_actions  splits and cash dividends (empty if not downloaded)
  dividend_events    cash dividends (symbol, ex_date, cash_rate, special), raw
  bars_1m_split_adj  bars_1m with prices divided, and volume multiplied, by the
                     cumulative split ratio of every split with ex_date after
                     the bar's date. RESEARCH VIEWING ONLY: it applies splits
                     that happen after the bar (full back-adjustment), which is
                     lookahead for a signal. Dividends are NOT adjusted.

Signals never use an adjusted view. They get raw bars plus the corporate-action
table and adjust point-in-time with ``kestrel_core.adjust.pit_adjust`` (Phase 4A,
owner): only actions with ex_date <= the decision date, so a later dividend or
split can never change an earlier signal.

Sealed holdout (Phase 4B): the views are clipped to dates before the governance
holdout boundary (bars by trading date, sessions by day, corporate actions by
ex_date) unless the caller holds a live ``HoldoutGrant``. A DuckDB connection can
still read any file with raw SQL, so this module has NO public connection or SQL
entry point (review finding): research reads only through the typed loaders in
``kestrel_lake.reader``, whose SQL is fixed. Ingest, which writes and checks the
whole lake, uses ``kestrel_lake.ingest_access``. Static guards keep ``duckdb`` and
Parquet imports inside kestrel_lake and kestrel_ingest.

The connection runs with TimeZone=UTC. Regular-hours bars fall between 13:30
and 21:00 UTC, so a bar's UTC date equals its New York trading date.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa

from kestrel_lake.holdout import HoldoutGrant, readable_until
from kestrel_lake.schemas import ACTION_SCHEMA

__all__: list[str] = []  # private: reader (sealed) and ingest_access (unsealed) only


def _lit(path: Path) -> str:
    # Paths are ours (not user/web input); still quote safely for SQL.
    return "'" + str(path).replace("'", "''") + "'"


def _sealed_connect(root: Path, grant: HoldoutGrant | None = None) -> duckdb.DuckDBPyConnection:
    """Views sealed at the holdout boundary unless ``grant`` is live (reader only)."""
    return _connect(root, readable_until(grant))


def _where(column: str, cutoff: date | None) -> str:
    # cutoff is a date object we computed (never caller text); isoformat is safe SQL.
    return "" if cutoff is None else f" WHERE {column} < DATE '{cutoff.isoformat()}'"


def _connect(root: Path, cutoff: date | None) -> duckdb.DuckDBPyConnection:
    """``cutoff``: first sealed date, or None for the whole lake (ingest/promotion)."""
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
        "hive_types = {'symbol': VARCHAR, 'year': INTEGER})" + _where("CAST(ts AS DATE)", cutoff)
    )
    con.execute(bars_sql)
    sessions = root / "calendar" / "sessions.parquet"
    if sessions.exists():
        sql = f"CREATE VIEW sessions AS SELECT * FROM read_parquet({_lit(sessions)})"  # noqa: S608
        con.execute(sql + _where("day", cutoff))
    actions = root / "corporate_actions" / "actions.parquet"
    if actions.exists():
        sql = f"CREATE VIEW corporate_actions AS SELECT * FROM read_parquet({_lit(actions)})"  # noqa: S608
        con.execute(sql + _where("ex_date", cutoff))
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
        CREATE VIEW dividend_events AS
        SELECT symbol, ex_date, cash_rate, special
        FROM corporate_actions
        WHERE type = 'cash_dividend'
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


def _query(con: duckdb.DuckDBPyConnection, sql: str, params: list[Any] | None) -> pa.Table:
    try:
        return con.sql(sql, params=params or None).to_arrow_table()
    finally:
        con.close()
