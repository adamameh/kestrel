"""Immutable daily snapshots of the forward lane in an object store (Phase 5A.2b).

Ingest publishes one snapshot per session: every file of the forward tree under
``snapshots/{day}/{attempt}/``, then the manifest ``snapshots/{day}.json`` last. All
objects are create-only, so the first manifest wins and never changes: the forecaster
and governance read exactly the same bytes, and an interrupted attempt is just unused
files. The manifest carries every file's SHA-256 (checked on download) and the exchange
calendar, because only ingest holds the Alpaca keys.
"""

from __future__ import annotations

import hashlib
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
from kestrel_lake.schemas import LakeError

__all__ = [
    "SnapshotManifest",
    "SnapshotObjects",
    "fetch_snapshot",
    "latest_manifest",
    "publish_snapshot",
    "read_manifest",
]

PREFIX: Final = "snapshots/"
SEARCH_DAYS: Final = 14
_FROZEN = ConfigDict(frozen=True, extra="forbid")


class SnapshotObjects(Protocol):
    def create(self, name: str, data: bytes) -> bool: ...

    def read(self, name: str) -> bytes | None: ...


class SnapshotSession(BaseModel):
    model_config = _FROZEN
    day: date
    open: time
    close: time


class SnapshotManifest(BaseModel):
    model_config = _FROZEN
    session: date
    created_at: UtcDatetime
    attempt: str = Field(pattern=r"^[0-9TZ]{8,32}$")
    files: dict[str, str] = Field(min_length=1)  # relative path -> sha256
    calendar_start: date
    calendar_end: date
    sessions: tuple[SnapshotSession, ...] = Field(min_length=1)

    def calendar(self) -> MarketCalendar:
        """Dates outside the stored range raise (unknown is never "closed")."""
        specs = [SessionSpec(s.day, s.open, s.close) for s in self.sessions]
        return MarketCalendar(StaticCalendarSource(self.calendar_start, self.calendar_end, specs))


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
    objects: SnapshotObjects, day: date, search_days: int = SEARCH_DAYS
) -> SnapshotManifest | None:
    """The newest snapshot dated on or before ``day``, at most ``search_days`` back."""
    for i in range(search_days + 1):
        m = read_manifest(objects, day - timedelta(days=i))
        if m is not None:
            return m
    return None


def publish_snapshot(
    objects: SnapshotObjects, root: Path, day: date, calendar: CalendarSnapshot, now: datetime
) -> SnapshotManifest:
    """Upload ``root`` and seal it with the manifest. If another run sealed this session
    first, its manifest is returned and ours is unused."""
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
        sessions=tuple(SnapshotSession(day=s.day, open=s.open, close=s.close)
                       for s in calendar.sessions),
    )  # fmt: skip
    if objects.create(_manifest_name(day), m.model_dump_json().encode()):
        return m
    won = read_manifest(objects, day)
    if won is None:
        raise LakeError(f"snapshot manifest for {day} disappeared")
    return won


def fetch_snapshot(objects: SnapshotObjects, m: SnapshotManifest, dest: Path) -> None:
    """Download into the empty directory ``dest``; every byte must match the manifest."""
    if dest.exists() and any(dest.iterdir()):
        raise LakeError(f"{dest} is not empty")
    for rel, sha in m.files.items():
        parts = PurePosixPath(rel)
        if parts.is_absolute() or ".." in parts.parts or "\\" in rel:
            raise LakeError(f"unsafe path in snapshot manifest: {rel!r}")
        data = objects.read(_file_name(m.session, m.attempt, rel))
        if data is None or hashlib.sha256(data).hexdigest() != sha:
            raise LakeError(f"snapshot {m.session}: {rel} is missing or changed")
        path = dest / parts
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
