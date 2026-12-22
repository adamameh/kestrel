"""Phase 4E: the lake split at holdout_start (synthetic lake; no real data)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from tests.validation.gate_world import HOLDOUT_START, write_lake

from kestrel_lake.holdout import issue_grant, load_policy
from kestrel_lake.reader import load_actions, load_bars, read_sessions
from kestrel_lake.schemas import ACTION_SCHEMA, LakeError
from kestrel_lake.split import (
    HOLDOUT_SESSIONS,
    SPLIT_MANIFEST,
    merge_lakes,
    post_holdout_files,
    split_lake,
    verify_holdout,
    verify_tree,
)

FIRST, LAST = date(2018, 1, 1), date(2026, 12, 18)


def _actions(root: Path) -> None:
    rows = [
        {"id": "a1", "symbol": "QQQ", "type": "cash_dividend", "ex_date": date(2024, 3, 18),
         "process_date": None, "old_rate": None, "new_rate": None, "cash_rate": 0.5},
        {"id": "a2", "symbol": "QQQ", "type": "cash_dividend", "ex_date": HOLDOUT_START,
         "process_date": None, "old_rate": None, "new_rate": None, "cash_rate": 0.6},
    ]  # fmt: skip
    (root / "corporate_actions").mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=ACTION_SCHEMA),
                   root / "corporate_actions" / "actions.parquet")  # fmt: skip


@pytest.fixture
def lake(tmp_path: Path) -> Path:
    root = tmp_path / "lake"
    write_lake(root, seed=3, drift=lambda _d: 0.0, holdout_drift=0.0)
    _actions(root)
    (root / "manifest.json").write_text('{"chunks": {}}')
    (root / "reports").mkdir()
    (root / "reports" / "QQQ.md").write_text("full-range report")
    return root


def _split(lake: Path, tmp: Path) -> tuple[Path, Path]:
    """(research tree, holdout batch-0001 tree); merge with ``h.parent``."""
    r, h = tmp / "research", tmp / "holdout" / "batch-0001"
    split_lake(lake, r, h, HOLDOUT_START)
    return r, h


def test_holdout_start_matches_the_frozen_policy() -> None:
    assert load_policy().holdout_start == HOLDOUT_START == date(2025, 6, 18)


def test_research_tree_has_nothing_on_or_after_holdout_start(lake: Path, tmp_path: Path) -> None:
    r, h = _split(lake, tmp_path)
    assert post_holdout_files(r, HOLDOUT_START) == []
    assert post_holdout_files(lake, HOLDOUT_START)  # the source did hold some
    days = [s.day for s in read_sessions(r, grant=issue_grant("x"))]
    assert days
    assert max(days) < HOLDOUT_START
    assert not (r / "manifest.json").exists()
    assert not (r / "reports").exists()  # full-range metadata is holdout-side only
    assert (h / "meta" / "reports" / "QQQ.md").exists()


def test_holdout_tree_holds_only_holdout_rows_and_rows_are_conserved(
    lake: Path, tmp_path: Path
) -> None:
    r, h = _split(lake, tmp_path)
    for f in h.glob("bars_1m/**/*.parquet"):
        ts = pq.read_table(f).column("ts").to_pylist()
        assert min(t.date() for t in ts) >= HOLDOUT_START
    assert f"bars_1m/symbol=QQQ/year=2025/{'holdout.parquet'}" in json.loads(
        (h / SPLIT_MANIFEST).read_text())["files"]  # fmt: skip

    def rows(root: Path, pattern: str) -> int:
        return sum(pq.read_metadata(f).num_rows for f in root.glob(pattern))

    for pat in ("bars_1m/**/*.parquet", "calendar/*.parquet", "corporate_actions/*.parquet"):
        assert rows(r, pat) + rows(h, pat) == rows(lake, pat), pat


def test_merge_rebuilds_exactly_the_source_lake_for_promotion(lake: Path, tmp_path: Path) -> None:
    r, h = _split(lake, tmp_path)
    full = merge_lakes(r, h.parent, tmp_path / "merged")
    g = issue_grant("cand")
    assert read_sessions(full, grant=g) == read_sessions(lake, grant=g)
    assert load_bars(full, "QQQ", FIRST, LAST, grant=g) == load_bars(lake, "QQQ", FIRST, LAST,
                                                                       grant=g)  # fmt: skip
    assert load_actions(full, ["QQQ"], grant=g) == load_actions(lake, ["QQQ"], grant=g)
    # without a grant the merged lake is still sealed by code (defense in depth)
    assert max(s.day for s in read_sessions(full)) < HOLDOUT_START


def test_verify_tree_catches_tamper_missing_and_unlisted(lake: Path, tmp_path: Path) -> None:
    r, h = _split(lake, tmp_path)
    assert verify_tree(r) == []
    assert verify_tree(h) == []
    f = next(h.glob("bars_1m/**/holdout.parquet"))
    f.write_bytes(f.read_bytes() + b"x")
    (h / "extra.parquet").write_bytes(b"")
    (r / "calendar" / "sessions.parquet").unlink()
    assert any(p.startswith("checksum mismatch") for p in verify_tree(h))
    assert "unlisted extra.parquet" in verify_tree(h)
    assert verify_tree(r) == ["missing calendar/sessions.parquet"]


def test_split_refuses_non_empty_outputs(lake: Path, tmp_path: Path) -> None:
    (tmp_path / "research").mkdir()
    (tmp_path / "research" / "old").write_text("x")
    with pytest.raises(LakeError, match="not empty"):
        _split(lake, tmp_path)


def test_files_wholly_on_one_side_keep_their_original_bytes(lake: Path, tmp_path: Path) -> None:
    r, h = _split(lake, tmp_path)
    y2018 = "bars_1m/symbol=QQQ/year=2018/data.parquet"
    assert (r / y2018).read_bytes() == (lake / y2018).read_bytes()
    y2026 = lake / "bars_1m/symbol=QQQ/year=2026/data.parquet"
    if y2026.exists():
        held = h / "bars_1m/symbol=QQQ/year=2026/holdout.parquet"
        assert held.read_bytes() == y2026.read_bytes()


def test_merge_refuses_a_name_collision(lake: Path, tmp_path: Path) -> None:
    r, h = _split(lake, tmp_path)
    f = next(r.glob("bars_1m/**/data.parquet"))
    clash = h / f.relative_to(r)
    clash.parent.mkdir(parents=True, exist_ok=True)
    clash.write_bytes(f.read_bytes())  # pre-holdout rows planted in the holdout tree
    with pytest.raises(LakeError):
        merge_lakes(r, h.parent, tmp_path / "m")


def test_merge_refuses_a_holdout_tree_with_pre_holdout_rows(lake: Path, tmp_path: Path) -> None:
    r, h = _split(lake, tmp_path)
    src = next(r.glob("bars_1m/**/data.parquet"))
    planted = h / "bars_1m/symbol=QQQ/year=2019/holdout.parquet"
    planted.parent.mkdir(parents=True, exist_ok=True)
    planted.write_bytes(src.read_bytes())
    with pytest.raises(LakeError, match="before the holdout start"):
        merge_lakes(r, h.parent, tmp_path / "m")


def test_a_later_holdout_batch_merges_as_new_objects(lake: Path, tmp_path: Path) -> None:
    """Owner (4E): later holdout data is a NEW batch with its own manifest. Here
    the later half of batch-0001 (bars and sessions) moves into batch-0002: the
    merge of both still rebuilds the source lake exactly."""
    import pyarrow.compute as pc  # noqa: PLC0415
    import pyarrow.parquet as pq  # noqa: PLC0415

    r, b1 = _split(lake, tmp_path)
    b2 = b1.parent / "batch-0002"
    sessions = pq.read_table(b1 / HOLDOUT_SESSIONS)
    days = sorted(sessions["day"].to_pylist())
    cut = pa.scalar(days[len(days) // 2], pa.date32())
    moved = sorted(b1.glob("bars_1m/symbol=*/year=*/holdout.parquet"))
    assert moved
    for f in moved:
        t = pq.read_table(f)
        late = pc.greater_equal(pc.cast(t["ts"], pa.date32()), cut)
        dst = b2 / f.relative_to(b1)
        dst.parent.mkdir(parents=True)
        pq.write_table(t.filter(late), dst)
        pq.write_table(t.filter(pc.invert(late)), f)
    late = pc.greater_equal(sessions["day"], cut)
    (b2 / HOLDOUT_SESSIONS).parent.mkdir(parents=True)
    pq.write_table(sessions.filter(late), b2 / HOLDOUT_SESSIONS)
    pq.write_table(sessions.filter(pc.invert(late)), b1 / HOLDOUT_SESSIONS)
    for b in (b1, b2):
        _remanifest(b)
    assert verify_holdout(b1.parent) == []
    full = merge_lakes(r, b1.parent, tmp_path / "merged")
    assert (full / moved[0].relative_to(b1).parent / "holdout-batch-0002.parquet").exists()
    g = issue_grant("c2")
    assert load_bars(full, "QQQ", FIRST, LAST, grant=g) == load_bars(lake, "QQQ", FIRST, LAST,
                                                                       grant=g)  # fmt: skip
    assert read_sessions(full, grant=g) == read_sessions(lake, grant=g)


def _remanifest(batch: Path) -> None:
    from kestrel_lake.split import sha256_file  # noqa: PLC0415

    data = json.loads((batch / SPLIT_MANIFEST).read_text()) if (
        batch / SPLIT_MANIFEST).exists() else {}  # fmt: skip
    data["files"] = {str(f.relative_to(batch)): {"sha256": sha256_file(f)}
                     for f in sorted(batch.rglob("*"))
                     if f.is_file() and f.name != SPLIT_MANIFEST}  # fmt: skip
    (batch / SPLIT_MANIFEST).write_text(json.dumps(data))


def test_holdout_root_with_non_batch_entries_or_duplicate_bars_is_refused(
    lake: Path, tmp_path: Path
) -> None:
    r, h = _split(lake, tmp_path)
    (h.parent / "stray.parquet").write_bytes(b"x")
    problems = verify_holdout(h.parent)
    assert problems
    assert "non-batch" in problems[0]
    with pytest.raises(LakeError, match="non-batch"):
        merge_lakes(r, h.parent, tmp_path / "m1")
    (h.parent / "stray.parquet").unlink()
    import shutil  # noqa: PLC0415

    shutil.copytree(h, h.parent / "batch-0002")  # the same rows uploaded twice
    with pytest.raises(LakeError, match="duplicate"):
        merge_lakes(r, h.parent, tmp_path / "m2")
