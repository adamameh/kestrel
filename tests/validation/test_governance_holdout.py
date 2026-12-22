"""Phase 4E: on the gcs backend the holdout is fetched from its own bucket AS
the promotion identity, only after the read is recorded, verified against its
split manifest, and merged with the research lake in a temp dir."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from tests.validation.fake_cloud import FakeCloud, use_fake_cloud
from tests.validation.gate_world import HOLDOUT_START, write_lake
from tests.validation.helpers import World, register, registry
from tests.validation.synth import window_spec

from kestrel_core.strategy_spec import StrategySpec
from kestrel_lake.split import split_lake
from kestrel_validation.promotion import HoldoutFetchError, open_holdout
from kestrel_validation.trials import RegistryRefusedError


@pytest.fixture
def trees(tmp_path: Path) -> tuple[Path, Path, Path]:
    src = tmp_path / "src"
    write_lake(src, seed=5, drift=lambda _d: 0.0, holdout_drift=0.0)
    r, h = tmp_path / "research", tmp_path / "holdout"
    split_lake(src, r, h / "batch-0001", HOLDOUT_START)  # the bucket holds batch trees
    return src, r, h


@pytest.fixture
def cloud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trees: tuple[Path, Path, Path]
) -> Iterator[FakeCloud]:
    yield from use_fake_cloud(tmp_path, monkeypatch, FakeCloud(holdout_dir=trees[2]))


def _candidate() -> StrategySpec:
    reg, _ = registry()
    register(reg)
    spec = window_spec(20, 30)
    World(4, 30, drift=0.0001).trial(spec)
    return spec


def test_holdout_is_fetched_as_promotion_after_the_read_is_recorded(
    cloud: FakeCloud, trees: tuple[Path, Path, Path]
) -> None:
    src, research, _ = trees
    spec = _candidate()
    reads_at_download: list[int] = []

    def check() -> None:
        reg, _ = registry()
        reads_at_download.append(sum(e.kind == "holdout_read" for e in reg.entries()))

    cloud.before_download = check
    with open_holdout(actor="promotion-job", spec=spec, lake_root=research) as h:
        days = [s.day for s in h.sessions()]
        assert max(days) >= HOLDOUT_START  # the merged lake reaches into the holdout
        merged_root = h._root
    assert reads_at_download == [1]  # recorded BEFORE the first byte was fetched
    assert ("holdout-b", "promotion") in cloud.opened
    assert {r for b, r in cloud.opened if b == "holdout-b"} == {"promotion"}
    assert {r for b, r in cloud.opened if b != "holdout-b"} == {"governance"}
    assert not merged_root.exists()  # temp dir removed after the read
    with (
        pytest.raises(RegistryRefusedError),
        open_holdout(actor="promotion-job", spec=spec, lake_root=research),
    ):  # still one read per candidate
        pass
    assert src.exists()


def test_unregistered_family_never_downloads(
    cloud: FakeCloud, trees: tuple[Path, Path, Path]
) -> None:
    with (
        pytest.raises(RegistryRefusedError),
        open_holdout(actor="promotion-job", spec=window_spec(20, 30), lake_root=trees[1]),
    ):
        pass
    assert "holdout-b" not in {b for b, _ in cloud.opened}


def test_tampered_holdout_tree_is_refused_and_the_read_is_spent(
    cloud: FakeCloud,  # noqa: ARG001 - installs the fake cloud
    trees: tuple[Path, Path, Path],
) -> None:
    f = next(trees[2].glob("batch-*/bars_1m/**/holdout.parquet"))
    f.write_bytes(f.read_bytes() + b"tamper")
    spec = _candidate()
    with (
        pytest.raises(HoldoutFetchError, match="fails its manifests"),
        open_holdout(actor="promotion-job", spec=spec, lake_root=trees[1]),
    ):
        pass
    reg, _ = registry()
    assert sum(e.kind == "holdout_read" for e in reg.entries()) == 1


def test_research_lake_holding_holdout_rows_is_refused(
    cloud: FakeCloud, trees: tuple[Path, Path, Path]
) -> None:
    spec = _candidate()
    with (
        pytest.raises(HoldoutFetchError, match="research lake holds holdout rows"),
        open_holdout(actor="promotion-job", spec=spec, lake_root=trees[0]),
    ):
        pass
    assert "holdout-b" not in {b for b, _ in cloud.opened}
