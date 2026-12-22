"""Resumable, idempotent historical downloader for the research lake.

Unit of work: one (symbol, calendar year) chunk == one Parquet partition. A chunk
is fetched in full, filtered to regular hours with Alpaca's calendar, merged into
its partition (deduplicated), and only then recorded in the manifest. An
interrupted chunk is simply re-fetched on the next run. Past years are marked
complete and skipped; the current year is re-fetched each run and merged.

The run stops when ``max_requests`` is reached (the client enforces it); work
already recorded stays recorded.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Final

from kestrel_core.errors import CalendarDataError
from kestrel_core.market_calendar import EXCHANGE_TZ, Session, SessionSpec
from kestrel_ingest.alpaca_calendar import fetch_sessions
from kestrel_ingest.alpaca_http import ReadOnlyAlpacaClient
from kestrel_ingest.bars import (
    PAGE_LIMIT,
    FilterStats,
    fetch_bar_pages,
    filter_regular_hours,
    rows_to_table,
)
from kestrel_ingest.corporate_actions import fetch_corporate_actions
from kestrel_ingest.lake import (
    ChunkRecord,
    Manifest,
    write_actions,
    write_partition,
    write_sessions,
    year_bounds,
)
from kestrel_lake.forward import destination_problem

__all__ = [
    "DEFAULT_SYMBOLS",
    "EARLIEST",
    "Chunk",
    "DownloadSummary",
    "estimate_requests",
    "last_complete_day",
    "plan_chunks",
    "run_download",
]

log = logging.getLogger(__name__)

DEFAULT_SYMBOLS: Final = ("QQQ", "TLT", "GLD", "XLE")  # see DECISIONS.md
EARLIEST: Final = date(2016, 1, 1)  # Alpaca docs: historical data "Since 2016"
# Upper bound for estimates: Alpaca returns 04:00-20:00 ET (960 minutes) per day.
_MAX_BARS_PER_DAY: Final = 960
_CALENDAR_LOOKAHEAD_DAYS: Final = 14
# The free plan refuses SIP queries touching the last 15 minutes (Alpaca docs).
SIP_LAG: Final = timedelta(minutes=16)
# It is not known whether Alpaca filters actions by ex_date or process_date. Ask past the
# end, then keep rows by ex_date, so an action processed weeks after it goes ex is found.
ACTIONS_LOOKAHEAD: Final = timedelta(days=45)


@dataclass(frozen=True)
class Chunk:
    symbol: str
    year: int
    first: date
    last: date

    @property
    def complete_when_done(self) -> bool:
        return self.last == date(self.year, 12, 31)


@dataclass
class DownloadSummary:
    chunks_done: list[str] = field(default_factory=list)
    chunks_skipped: list[str] = field(default_factory=list)
    actions: int = 0
    requests: int = 0
    stats: FilterStats = field(default_factory=FilterStats)


def last_complete_day(now: datetime) -> date:
    """Yesterday in New York: today's bars are not complete (and Basic SIP lags)."""
    return now.astimezone(EXCHANGE_TZ).date() - timedelta(days=1)


def plan_chunks(
    manifest: Manifest, symbols: list[str], start: date, end: date
) -> tuple[list[Chunk], list[str]]:
    todo: list[Chunk] = []
    skipped: list[str] = []
    for sym in symbols:
        for year in range(start.year, end.year + 1):
            b = year_bounds(year, start, end)
            if b is None:
                continue
            if manifest.is_complete(sym, year):
                skipped.append(Manifest.key(sym, year))
                continue
            todo.append(Chunk(sym, year, b[0], b[1]))
    return todo, skipped


def _weekdays(lo: date, hi: date) -> int:
    n, d = 0, lo
    while d <= hi:
        n += d.weekday() < 5
        d += timedelta(days=1)
    return n


def estimate_requests(chunks: list[Chunk], start: date, end: date, *, actions: bool) -> int:
    """Upper-bound request count: bar pages + 1 calendar + corporate-action years."""
    bars = sum(
        math.ceil(_weekdays(c.first, c.last) * _MAX_BARS_PER_DAY / PAGE_LIMIT) for c in chunks
    )
    years = (end + ACTIONS_LOOKAHEAD).year - start.year + 1
    return bars + 1 + (years if actions else 0)


def _local_midnight_utc(d: date) -> datetime:
    return datetime.combine(d, time(0, 0), tzinfo=EXCHANGE_TZ).astimezone(UTC)


def _session_map(specs: list[SessionSpec]) -> dict[date, Session]:
    out = {}
    for s in specs:
        out[s.day] = Session(
            day=s.day,
            open_utc=datetime.combine(s.day, s.open, tzinfo=EXCHANGE_TZ).astimezone(UTC),
            close_utc=datetime.combine(s.day, s.close, tzinfo=EXCHANGE_TZ).astimezone(UTC),
        )
    return out


def _exchange_date(t: datetime) -> date:
    return t.astimezone(EXCHANGE_TZ).date()


def run_download(  # noqa: PLR0913 - keyword-only run settings
    client: ReadOnlyAlpacaClient,
    root: Path,
    *,
    symbols: list[str],
    start: date,
    end: date,
    feed: str,
    now: Callable[[], datetime],
    git_sha: str | None = None,
    with_actions: bool = True,
) -> DownloadSummary:
    if start < EARLIEST:
        raise ValueError(f"start must be >= {EARLIEST.isoformat()}")
    if end < start:
        raise ValueError("end must be >= start")
    problem = destination_problem(root, start, end)
    if problem is not None:  # F36: sealed and forward dates never enter the research lake
        raise ValueError(f"refusing to download: {problem}")
    manifest = Manifest.load_or_new(root, feed)
    manifest.git_sha = git_sha
    chunks, skipped = plan_chunks(manifest, symbols, start, end)
    summary = DownloadSummary(chunks_skipped=skipped)

    # Look past `end`: if `end` is a weekend or holiday, a later session proves
    # the calendar really covers it. Then trim back to [start, end].
    fetched = fetch_sessions(client, start, end + timedelta(days=_CALENDAR_LOOKAHEAD_DAYS))
    if not any(s.day >= end for s in fetched):
        raise CalendarDataError("Alpaca calendar does not cover the requested range")
    specs = [s for s in fetched if s.day <= end]
    write_sessions(root, specs)
    sessions = _session_map(specs)
    covered = (start, end)
    latest = now().astimezone(UTC) - SIP_LAG

    for c in chunks:
        before = client.request_count
        rows = []
        stats = FilterStats()
        day_end = _local_midnight_utc(c.last + timedelta(days=1)) - timedelta(seconds=1)
        clipped = day_end > latest  # not all of it exists yet: never "complete"
        for page in fetch_bar_pages(
            client,
            c.symbol,
            _local_midnight_utc(c.first),
            min(day_end, latest),
            feed=feed,
        ):
            kept, st = filter_regular_hours(page, sessions, covered, _exchange_date)
            rows.extend(kept)
            stats.add(st)
        n, sha = write_partition(root, c.symbol, c.year, rows_to_table(rows))
        key = Manifest.key(c.symbol, c.year)
        manifest.chunks[key] = ChunkRecord(
            fetched_through=min(c.last, _exchange_date(latest)).isoformat(),
            complete=c.complete_when_done and not clipped,
            rows=n,
            sha256=sha,
            requests=client.request_count - before,
            dropped_outside_session=stats.dropped_outside_session,
            dropped_closed_day=stats.dropped_closed_day,
            closed_days=dict(sorted(stats.closed_days.items())),
            fetched_at=now().astimezone(UTC).isoformat(),
        )
        manifest.save(root)
        summary.chunks_done.append(key)
        summary.stats.add(stats)
        log.info("chunk %s: %d rows, %d requests", key, n, client.request_count - before)

    if with_actions:
        found = fetch_corporate_actions(client, symbols, start, end + ACTIONS_LOOKAHEAD)
        summary.actions = write_actions(root, [a for a in found if start <= a["ex_date"] <= end])
    summary.requests = client.request_count
    return summary
