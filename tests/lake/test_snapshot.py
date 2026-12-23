"""Forward-lane snapshots: sealed once, verified on download, calendar included."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from pathlib import Path

import pytest

from kestrel_core.errors import CalendarDataError
from kestrel_core.market_calendar import CalendarSnapshot, SessionSpec
from kestrel_lake.schemas import LakeError
from kestrel_lake.snapshot import (
    fetch_snapshot,
    latest_manifest,
    publish_snapshot,
    read_manifest,
)
from kestrel_validation.chain_store import MemoryObjects

D = date(2027, 1, 4)
NOW = datetime(2027, 1, 4, 21, 21, tzinfo=UTC)
CAL = CalendarSnapshot(D, date(2027, 1, 8), (
    SessionSpec(D, time(9, 30), time(16, 0)),
    SessionSpec(date(2027, 1, 5), time(9, 30), time(13, 0)),
))  # fmt: skip


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "src"
    (root / "bars" / "symbol=QQQ").mkdir(parents=True)
    (root / "bars" / "symbol=QQQ" / "data.parquet").write_bytes(b"\x00bars")
    (root / "manifest.json").write_text("{}")
    (root / ".tmp-half-written").write_text("no")
    return root


def test_round_trip_and_calendar(tree: Path, tmp_path: Path) -> None:
    o = MemoryObjects()
    m = publish_snapshot(o, tree, D, CAL, NOW)
    assert read_manifest(o, D) == m
    assert latest_manifest(o, date(2027, 1, 7)) == m
    assert latest_manifest(o, date(2027, 1, 30)) is None  # too old to rely on
    out = tmp_path / "out"
    fetch_snapshot(o, m, out)
    assert (out / "bars/symbol=QQQ/data.parquet").read_bytes() == b"\x00bars"
    assert not (out / ".tmp-half-written").exists()
    cal = m.calendar()
    s = cal.session_on(date(2027, 1, 5))
    assert s is not None
    assert s.close_utc == datetime(2027, 1, 5, 18, 0, tzinfo=UTC)
    assert cal.session_on(date(2027, 1, 6)) is None
    with pytest.raises(CalendarDataError):  # past the stored range is unknown, not closed
        cal.session_on(date(2027, 1, 9))


def test_the_first_seal_wins(tree: Path) -> None:
    o = MemoryObjects()
    first = publish_snapshot(o, tree, D, CAL, NOW)
    before = o.data[f"snapshots/{D}.json"]
    (tree / "manifest.json").write_text('{"changed": 1}')
    again = publish_snapshot(o, tree, D, CAL, NOW.replace(minute=31))
    assert again == first
    assert o.data[f"snapshots/{D}.json"] == before


def test_changed_missing_or_unsafe_files_are_refused(tree: Path, tmp_path: Path) -> None:
    o = MemoryObjects()
    m = publish_snapshot(o, tree, D, CAL, NOW)
    key = f"snapshots/{D}/{m.attempt}/manifest.json"
    good = o.data[key]
    o.data[key] = b"{ }"
    with pytest.raises(LakeError, match="missing or changed"):
        fetch_snapshot(o, m, tmp_path / "a")
    del o.data[key]
    with pytest.raises(LakeError, match="missing or changed"):
        fetch_snapshot(o, m, tmp_path / "b")
    o.data[key] = good
    for rel in ("../evil", "/etc/evil", "a/../../evil"):
        with pytest.raises(LakeError, match="unsafe"):
            fetch_snapshot(o, m.model_copy(update={"files": {rel: "0"}}), tmp_path / "c")
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "x").write_text("old")
    with pytest.raises(LakeError, match="not empty"):
        fetch_snapshot(o, m, tmp_path / "d")


def test_a_manifest_filed_under_another_day_is_refused(tree: Path) -> None:
    o = MemoryObjects()
    publish_snapshot(o, tree, D, CAL, NOW)
    o.data["snapshots/2027-01-05.json"] = o.data[f"snapshots/{D}.json"]
    with pytest.raises(LakeError, match="names"):
        read_manifest(o, date(2027, 1, 5))
