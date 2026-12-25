"""Forward-lane snapshots: sealed once, verified on download, calendar included."""

from __future__ import annotations

import hashlib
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
    (root / "manifest.json").write_text('{"feed": "sip"}')
    (root / ".tmp-half-written").write_text("no")
    return root


def test_round_trip_and_calendar(tree: Path, tmp_path: Path) -> None:
    o = MemoryObjects()
    m = publish_snapshot(o, tree, D, CAL, NOW)
    assert read_manifest(o, D) == m
    assert latest_manifest(o, date(2027, 1, 7)) == m
    assert latest_manifest(o, date(2027, 6, 1)) is None  # too old to rely on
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
    (tree / "manifest.json").write_text('{"feed": "sip", "changed": 1}')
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


# ------------------------------------------------------------------ the feed
def test_a_snapshot_without_the_field_is_accepted_only_on_its_inner_manifest(
    tree: Path, tmp_path: Path
) -> None:
    """The format of every snapshot sealed so far: no top-level ``feed`` at all."""
    o = MemoryObjects()
    m = publish_snapshot(o, tree, D, CAL, NOW)
    assert b"feed" not in o.data[f"snapshots/{D}.json"]
    assert m.feed is None
    fetch_snapshot(o, m, tmp_path / "ok")
    key = f"snapshots/{D}/{m.attempt}/manifest.json"
    for n, bad in enumerate((b'{"feed": "iex"}', b"{}", b"[]", b"not json", b'{"feed": null}')):
        o.data[key] = bad
        forged = m.model_copy(
            update={"files": {**m.files, "manifest.json": hashlib.sha256(bad).hexdigest()}}
        )
        with pytest.raises(LakeError, match="feed"):
            fetch_snapshot(o, forged, tmp_path / str(n))
        assert not (tmp_path / str(n)).exists()  # nothing of it was written
    without = m.model_copy(update={"files": {k: v for k, v in m.files.items() if "json" not in k}})
    with pytest.raises(LakeError, match="missing or changed"):
        fetch_snapshot(o, without, tmp_path / "none")


def test_a_named_feed_must_be_sip_and_agree_with_the_inner_one(tree: Path, tmp_path: Path) -> None:
    o = MemoryObjects()
    m = publish_snapshot(o, tree, D, CAL, NOW, name_feed=True)
    assert m.feed == "sip"
    assert read_manifest(o, D) == m
    fetch_snapshot(o, m, tmp_path / "ok")
    with pytest.raises(LakeError, match="feed is 'iex'"):
        fetch_snapshot(o, m.model_copy(update={"feed": "iex"}), tmp_path / "bad")


@pytest.mark.parametrize("inner", ['{"feed": "iex"}', "{}", None])
def test_another_feed_is_never_sealed(tree: Path, inner: str | None) -> None:
    (tree / "manifest.json").unlink()
    if inner is not None:
        (tree / "manifest.json").write_text(inner)
    o = MemoryObjects()
    with pytest.raises(LakeError, match="feed"):
        publish_snapshot(o, tree, D, CAL, NOW)
    assert o.data == {}
