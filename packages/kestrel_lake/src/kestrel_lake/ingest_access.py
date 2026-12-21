"""Unsealed lake access for the ingest pipeline ONLY (Phase 4B).

Ingest writes the lake and checks its quality over every date, so it must see the
holdout. Only ``kestrel_ingest`` may import this module (static guard in
tests/validation/test_guards.py); research, backtester and validation code read
through the sealed ``kestrel_lake.reader`` / ``kestrel_lake.query``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa

from kestrel_core.market_calendar import SessionSpec
from kestrel_lake.query import _connect, _query
from kestrel_lake.reader import _read_sessions

__all__ = ["connect_ingest", "query_ingest", "read_sessions_ingest"]


def connect_ingest(root: Path) -> duckdb.DuckDBPyConnection:
    return _connect(root, None)


def query_ingest(root: Path, sql: str, params: list[Any] | None = None) -> pa.Table:
    return _query(_connect(root, None), sql, params)


def read_sessions_ingest(root: Path) -> list[SessionSpec]:
    return _read_sessions(root, None)
