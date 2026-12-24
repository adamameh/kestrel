"""Immutable daily snapshots of the forward lane in an object store (Phase 5A.2b).

Ingest publishes one snapshot per session: every file of the forward tree under
``snapshots/{day}/{attempt}/``, then the manifest ``snapshots/{day}.json`` last. All
objects are create-only, so the first manifest wins and never changes: the forecaster
and governance read exactly the same bytes, and an interrupted attempt is just unused
files. ``snapshots/calendar-{day}.json`` is the exchange calendar as fetched on ``day``,
stored even when the market is closed. The manifest carries every file's SHA-256
(checked on download) and the exchange calendar, because only ingest holds the Alpaca keys.

Every snapshot is checked for the SIP feed before it is sealed and before it is used. The
lake's own ``manifest.json`` inside it always names the feed; the snapshot manifest may too.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Iterator
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path, PurePosixPath
from typing import Final, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from kestrel_core.domain_types import UtcDatetime, ensure_utc
from kestrel_core.market_calendar import (
    CalendarSnapshot,
    MarketCalendar,
    SessionSpec,
    StaticCalendarSource,
)
from kestrel_lake.schemas import FORWARD_FEED, LakeError, WrongFeed

__all__ = [
    "KnownCalendar",
    "SnapshotManifest",
    "SnapshotObjects",
    "check_snapshot",
    "fetch_snapshot",
    "has_calendar",
    "latest_calendar",
    "latest_manifest",
    "publish_calendar",
    "publish_snapshot",
    "read_manifest",
]

PREFIX: Final = "snapshots/"
LAKE_MANIFEST: Final = "manifest.json"  # written by the downloader, one of the files
SEARCH_DAYS: Final = 120  # as long as a stored calendar reaches ahead (ingest)
_FROZEN = ConfigDict(frozen=True, extra="forbid")


class SnapshotObjects(Protocol):
    def create(self, name: str, data: bytes) -> bool: ...

    def read(self, name: str) -> bytes | None: ...


class SnapshotSession(BaseModel):
    model_config = _FROZEN
    day: date
    open: time
    close: time


class _WithCalendar(BaseModel):
    model_config = _FROZEN
    created_at: UtcDatetime
    calendar_start: date
    calendar_end: date
    sessions: tuple[SnapshotSession, ...] = Field(min_length=1)

    def calendar(self) -> MarketCalendar:
        """Dates outside the stored range raise (unknown is never "closed")."""
        specs = [SessionSpec(s.day, s.open, s.close) for s in self.sessions]
        return MarketCalendar(StaticCalendarSource(self.calendar_start, self.calendar_end, specs))


class SnapshotManifest(_WithCalendar):
    session: date
    attempt: str = Field(pattern=r"^[0-9TZ]{8,32}$")
    files: dict[str, str] = Field(min_length=1)  # relative path -> sha256
    # Absent in snapshots sealed before 2026-12-24 code: the lake's manifest decides alone.
    feed: str | None = None


class StoredCalendar(_WithCalendar):
    fetched_on: date


@dataclass(frozen=True)
class KnownCalendar:
    calendar: MarketCalendar
    fetched_on: date  # exchange date; proves nothing about later days
    snapshot: SnapshotManifest | None  # of that same day


def _specs(c: CalendarSnapshot) -> tuple[SnapshotSession, ...]:
    return tuple(SnapshotSession(day=s.day, open=s.open, close=s.close) for s in c.sessions)


def _calendar_name(day: date) -> str:
    return f"{PREFIX}calendar-{day.isoformat()}.json"


def has_calendar(objects: SnapshotObjects, day: date) -> bool:
    return objects.read(_calendar_name(day)) is not None


def publish_calendar(objects: SnapshotObjects, calendar: CalendarSnapshot, now: datetime) -> bool:
    """Store the calendar fetched just now, once per exchange day. The day it is filed
    under is the day of ``now``, so it cannot claim to know a later one."""
    day = MarketCalendar.exchange_date(now)
    c = StoredCalendar(fetched_on=day, created_at=ensure_utc(now), sessions=_specs(calendar),
                       calendar_start=calendar.covered_start,
                       calendar_end=calendar.covered_end)  # fmt: skip
    return objects.create(_calendar_name(day), c.model_dump_json().encode())


def latest_calendar(
    objects: SnapshotObjects, day: date, search_days: int = SEARCH_DAYS
) -> KnownCalendar | None:
    """The newest stored calendar. On the same day the snapshot's own comes first, so the
    forecaster and governance use one calendar."""
    for i in range(search_days + 1):
        d = day - timedelta(days=i)
        m = read_manifest(objects, d)
        if m is not None:
            on = min(d, MarketCalendar.exchange_date(m.created_at))
            return KnownCalendar(m.calendar(), on, m)
        raw = objects.read(_calendar_name(d))
        if raw is None:
            continue
        try:
            c = StoredCalendar.model_validate_json(raw)
        except ValidationError as exc:
            raise LakeError(f"stored calendar for {d} is invalid") from exc
        if c.fetched_on != d or MarketCalendar.exchange_date(c.created_at) != d:
            raise LakeError(f"stored calendar for {d} was not fetched that day")
        return KnownCalendar(c.calendar(), d, None)
    return None


def _manifest_name(day: date) -> str:
    return f"{PREFIX}{day.isoformat()}.json"


def _file_name(m_day: date, attempt: str, rel: str) -> str:
    return f"{PREFIX}{m_day.isoformat()}/{attempt}/{rel}"


def read_manifest(objects: SnapshotObjects, day: date) -> SnapshotManifest | None:
    raw = objects.read(_manifest_name(day))
    if raw is None:
        return None
    try:
        m = SnapshotManifest.model_validate_json(raw)
    except ValidationError as exc:
        raise LakeError(f"snapshot manifest for {day} is invalid") from exc
    if m.session != day:
        raise LakeError(f"snapshot manifest for {day} names {m.session}")
    return m


def latest_manifest(
    objects: SnapshotObjects,
    day: date,
    search_days: int = SEARCH_DAYS,
    *,
    skip: Collection[date] = (),
) -> SnapshotManifest | None:
    """The newest snapshot dated on or before ``day``, at most ``search_days`` back.
    ``skip``: snapshots the owner has declared bad; they are not even read."""
    for i in range(search_days + 1):
        d = day - timedelta(days=i)
        if d in skip:
            continue
        m = read_manifest(objects, d)
        if m is not None:
            return m
    return None


def _require_feed(what: str, lake_manifest: bytes | None) -> None:
    try:
        feed = None if lake_manifest is None else json.loads(lake_manifest)["feed"]
    except (ValueError, KeyError, TypeError) as exc:
        raise WrongFeed(f"{what}: {LAKE_MANIFEST} does not name a feed") from exc
    if feed != FORWARD_FEED:
        raise WrongFeed(f"{what}: feed is {feed!r}, not {FORWARD_FEED!r}")


def publish_snapshot(  # noqa: PLR0913 - one call seals one snapshot
    objects: SnapshotObjects, root: Path, day: date, calendar: CalendarSnapshot, now: datetime,
    *, name_feed: bool = False,
) -> SnapshotManifest:  # fmt: skip
    """Upload ``root`` and seal it with the manifest. If another run sealed this session
    first, its manifest is returned and ours is unused. ``name_feed`` writes the ``feed``
    field, which code before 2026-12-24 cannot read."""
    inner = root / LAKE_MANIFEST
    _require_feed(f"snapshot {day} not sealed", inner.read_bytes() if inner.exists() else None)
    attempt = f"{ensure_utc(now):%Y%m%dT%H%M%S%fZ}"
    files = {}
    for p in sorted(root.rglob("*")):
        if not p.is_file() or p.name.startswith("."):
            continue
        rel, data = p.relative_to(root).as_posix(), p.read_bytes()
        if not objects.create(_file_name(day, attempt, rel), data):
            raise LakeError(f"snapshot attempt {attempt} already exists")
        files[rel] = hashlib.sha256(data).hexdigest()
    m = SnapshotManifest(
        session=day, created_at=ensure_utc(now), attempt=attempt, files=files,
        calendar_start=calendar.covered_start, calendar_end=calendar.covered_end,
        sessions=_specs(calendar), feed=FORWARD_FEED if name_feed else None,
    )  # fmt: skip
    if objects.create(_manifest_name(day), m.model_dump_json(exclude_none=True).encode()):
        return m
    won = read_manifest(objects, day)
    if won is None:
        raise LakeError(f"snapshot manifest for {day} disappeared")
    return won


def _verified(objects: SnapshotObjects, m: SnapshotManifest) -> Iterator[tuple[str, bytes]]:
    """Every file of the snapshot, checked. Paths and feed are checked before the first."""
    for rel in m.files:
        parts = PurePosixPath(rel)
        if parts.is_absolute() or ".." in parts.parts or "\\" in rel:
            raise LakeError(f"unsafe path in snapshot manifest: {rel!r}")
    if m.feed is not None and m.feed != FORWARD_FEED:
        raise WrongFeed(f"snapshot {m.session}: feed is {m.feed!r}, not {FORWARD_FEED!r}")
    inner = objects.read(_file_name(m.session, m.attempt, LAKE_MANIFEST))
    if inner is None or hashlib.sha256(inner).hexdigest() != m.files.get(LAKE_MANIFEST):
        raise LakeError(f"snapshot {m.session}: {LAKE_MANIFEST} is missing or changed")
    _require_feed(f"snapshot {m.session}", inner)
    for rel, sha in m.files.items():
        data = objects.read(_file_name(m.session, m.attempt, rel))
        if data is None or hashlib.sha256(data).hexdigest() != sha:
            raise LakeError(f"snapshot {m.session}: {rel} is missing or changed")
        yield rel, data


def check_snapshot(objects: SnapshotObjects, m: SnapshotManifest) -> None:
    """Raise what ``fetch_snapshot`` would, and write nothing."""
    for _ in _verified(objects, m):
        pass


def fetch_snapshot(objects: SnapshotObjects, m: SnapshotManifest, dest: Path) -> None:
    """Download into the empty directory ``dest``; every byte must match the manifest, and
    nothing is written unless the snapshot is SIP."""
    if dest.exists() and any(dest.iterdir()):
        raise LakeError(f"{dest} is not empty")
    for rel, data in _verified(objects, m):
        path = dest / PurePosixPath(rel)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
