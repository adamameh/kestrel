"""Local research lake: Parquet partitions, calendar, corporate actions, manifest.

Layout under ``root`` (default ``data/lake``, gitignored)::

    bars_1m/symbol=QQQ/year=2016/data.parquet   raw 1m bars, regular hours only
    calendar/sessions.parquet                    Alpaca calendar used to filter
    corporate_actions/actions.parquet            splits + cash dividends
    manifest.json                                which chunks are complete
    reports/<SYMBOL>.json, reports/<SYMBOL>.md   data-quality reports

Idempotency: a partition write merges with what is on disk and keeps one row per
timestamp (newest fetch wins), then replaces the file atomically. Re-running a
download never duplicates rows. Partition files do not store ``symbol``/``year``
columns; DuckDB supplies them from the hive path.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any, Final

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from kestrel_core.market_calendar import EXCHANGE_TZ, SessionSpec
from kestrel_ingest.bars import BAR_SCHEMA
from kestrel_ingest.corporate_actions import ACTION_SCHEMA

__all__ = [
    "DEFAULT_ROOT",
    "MANIFEST_VERSION",
    "ChunkRecord",
    "LakeError",
    "Manifest",
    "atomic_write_bytes",
    "partition_path",
    "read_sessions",
    "write_actions",
    "write_partition",
    "write_sessions",
]

DEFAULT_ROOT: Final = Path("data/lake")
MANIFEST_VERSION: Final = 1

SESSION_SCHEMA: Final = pa.schema(
    [
        pa.field("day", pa.date32(), nullable=False),
        pa.field("open_local", pa.string(), nullable=False),  # "HH:MM" exchange time
        pa.field("close_local", pa.string(), nullable=False),
        pa.field("open_utc", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("close_utc", pa.timestamp("us", tz="UTC"), nullable=False),
    ]
)


class LakeError(RuntimeError):
    """The lake on disk is inconsistent with the request (e.g. feed mismatch)."""


def atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _atomic_write_table(path: Path, table: pa.Table) -> str:
    sink = pa.BufferOutputStream()
    pq.write_table(table, sink, compression="zstd")
    data = sink.getvalue().to_pybytes()
    atomic_write_bytes(path, data)
    return hashlib.sha256(data).hexdigest()


def partition_path(root: Path, symbol: str, year: int) -> Path:
    if not symbol.isalnum() or not symbol.isupper():
        raise ValueError("symbol must be upper-case alphanumeric")
    return root / "bars_1m" / f"symbol={symbol}" / f"year={year}" / "data.parquet"


def _dedupe_sorted(table: pa.Table) -> pa.Table:
    """One row per ts; the row with the highest _src (newest fetch) wins."""
    con = duckdb.connect()
    try:
        con.register("t", table)
        cols = ", ".join(f'"{n}"' for n in BAR_SCHEMA.names)
        out = con.sql(
            f"SELECT {cols} FROM t "  # noqa: S608 - column names are constants
            "QUALIFY row_number() OVER (PARTITION BY ts ORDER BY _src DESC) = 1 "
            "ORDER BY ts"
        ).to_arrow_table()
    finally:
        con.close()
    return pa.Table.from_batches([], schema=BAR_SCHEMA) if out is None else out.cast(BAR_SCHEMA)


def write_partition(root: Path, symbol: str, year: int, new: pa.Table) -> tuple[int, str]:
    """Merge ``new`` into the partition file. Returns (row count, sha256)."""
    if new.schema != BAR_SCHEMA:
        raise LakeError("bars table does not match BAR_SCHEMA")
    path = partition_path(root, symbol, year)
    parts = []
    if path.exists():
        old = pq.read_table(path).cast(BAR_SCHEMA)
        parts.append(old.append_column("_src", pa.array([0] * old.num_rows, pa.int8())))
    parts.append(new.append_column("_src", pa.array([1] * new.num_rows, pa.int8())))
    merged = _dedupe_sorted(pa.concat_tables(parts))
    sha = _atomic_write_table(path, merged)
    return merged.num_rows, sha


def write_sessions(root: Path, sessions: Sequence[SessionSpec]) -> None:
    """Merge sessions into the stored calendar by day.

    A day already stored with different times raises: the calendar changed
    under data that was filtered with it, which needs a human look.
    """
    merged: dict[date, SessionSpec] = {}
    if (root / "calendar" / "sessions.parquet").exists():
        merged = {s.day: s for s in read_sessions(root)}
    for s in sessions:
        old = merged.get(s.day)
        if old is not None and old != s:
            raise LakeError(f"calendar for {s.day.isoformat()} changed since it was stored")
        merged[s.day] = s
    rows = []
    for s in sorted(merged.values(), key=lambda x: x.day):
        o = datetime.combine(s.day, s.open, tzinfo=EXCHANGE_TZ).astimezone(UTC)
        c = datetime.combine(s.day, s.close, tzinfo=EXCHANGE_TZ).astimezone(UTC)
        rows.append(
            {
                "day": s.day,
                "open_local": s.open.strftime("%H:%M"),
                "close_local": s.close.strftime("%H:%M"),
                "open_utc": o,
                "close_utc": c,
            }
        )
    _atomic_write_table(
        root / "calendar" / "sessions.parquet", pa.Table.from_pylist(rows, schema=SESSION_SCHEMA)
    )


def read_sessions(root: Path) -> list[SessionSpec]:
    path = root / "calendar" / "sessions.parquet"
    if not path.exists():
        raise LakeError("no calendar in the lake; run the download first")
    out = []
    for r in pq.read_table(path).to_pylist():
        oh, om = (int(x) for x in r["open_local"].split(":"))
        ch, cm = (int(x) for x in r["close_local"].split(":"))
        out.append(SessionSpec(day=r["day"], open=time(oh, om), close=time(ch, cm)))
    return out


def write_actions(root: Path, rows: list[dict[str, Any]]) -> int:
    """Merge into the corporate-actions table by id (newest fetch wins).

    Merging (not replacing) matters: a narrower re-run must not drop older
    splits, or the split-adjusted view would silently change.
    """
    path = root / "corporate_actions" / "actions.parquet"
    by_id: dict[str, dict[str, Any]] = {}
    if path.exists():
        by_id = {r["id"]: r for r in pq.read_table(path).cast(ACTION_SCHEMA).to_pylist()}
    by_id.update({r["id"]: r for r in rows})
    table = pa.Table.from_pylist(
        sorted(by_id.values(), key=lambda r: (r["symbol"], r["ex_date"], r["id"])),
        schema=ACTION_SCHEMA,
    )
    _atomic_write_table(path, table)
    return int(table.num_rows)


@dataclass
class ChunkRecord:
    fetched_through: str  # ISO date of the last day requested
    complete: bool  # True when the whole calendar year has been fetched
    rows: int
    sha256: str
    requests: int
    dropped_outside_session: int
    dropped_closed_day: int
    fetched_at: str
    # Older manifests lack this; it fills in when the chunk is re-fetched.
    closed_days: dict[str, dict[str, Any]] = field(default_factory=dict)


@dataclass
class Manifest:
    feed: str
    adjustment: str = "raw"
    session_filter: str = "regular"
    version: int = MANIFEST_VERSION
    chunks: dict[str, ChunkRecord] = field(default_factory=dict)
    git_sha: str | None = None

    @staticmethod
    def key(symbol: str, year: int) -> str:
        return f"{symbol}/{year}"

    @classmethod
    def path(cls, root: Path) -> Path:
        return root / "manifest.json"

    @classmethod
    def load_or_new(cls, root: Path, feed: str) -> Manifest:
        p = cls.path(root)
        if not p.exists():
            return cls(feed=feed)
        raw = json.loads(p.read_text())
        if raw.get("version") != MANIFEST_VERSION:
            raise LakeError("manifest version mismatch")
        m = cls(
            feed=raw["feed"],
            adjustment=raw["adjustment"],
            session_filter=raw["session_filter"],
            chunks={k: ChunkRecord(**v) for k, v in raw["chunks"].items()},
            git_sha=raw.get("git_sha"),
        )
        if m.feed != feed:
            raise LakeError(
                f"lake was built from feed={m.feed!r}; refusing to mix in feed={feed!r}"
            )
        if m.adjustment != "raw" or m.session_filter != "regular":
            raise LakeError("lake settings do not match this downloader")
        return m

    def is_complete(self, symbol: str, year: int) -> bool:
        rec = self.chunks.get(self.key(symbol, year))
        return rec is not None and rec.complete

    def save(self, root: Path) -> None:
        body = asdict(self)
        atomic_write_bytes(
            self.path(root), (json.dumps(body, indent=2, sort_keys=True) + "\n").encode()
        )


def year_bounds(year: int, first: date, last: date) -> tuple[date, date] | None:
    lo, hi = max(first, date(year, 1, 1)), min(last, date(year, 12, 31))
    return (lo, hi) if lo <= hi else None
