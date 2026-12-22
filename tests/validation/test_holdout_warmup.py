"""Owner decision F45: the holdout run may warm up on research bars dated before it."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

import pytest
from tests.validation.gate_world import HOLDOUT_START, in_sample_days, write_lake
from tests.validation.synth import window_spec

from kestrel_core.strategy_spec import StrategySpec
from kestrel_lake.holdout import HoldoutSealedError
from kestrel_lake.reader import load_bars, read_sessions
from kestrel_models.indicators import WINDOW
from kestrel_validation import promotion


def _ranged() -> StrategySpec:
    body: dict[str, Any] = window_spec(20, 30).model_dump(mode="json")
    body["entry"]["all_of"].append({
        "left": {"kind": "price"}, "op": "gt",
        "right": {"kind": "expected_range_lower", "multiple": 5.0}})  # fmt: skip
    return StrategySpec.model_validate(body)


@pytest.fixture
def lake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    write_lake(tmp_path, seed=3, drift=lambda _d: 0.0, holdout_drift=0.0)
    monkeypatch.setattr(promotion, "LAKE_ROOT", tmp_path)
    return tmp_path


def test_warm_up_bars_are_research_bars_from_before_the_holdout(
    lake: Path,  # noqa: ARG001 - this lake also holds sealed rows
) -> None:
    got = promotion._warmup_bars(_ranged())["QQQ"]
    days = sorted({b.day for b in got})
    assert days == in_sample_days()[-WINDOW - 1 :]
    assert days[-1] < HOLDOUT_START


def test_warm_up_goes_through_the_sealed_reader(
    lake: Path,  # noqa: ARG001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if the session list were wrong, the reader refuses sealed dates."""
    real = read_sessions

    def leaky(root: Path) -> list[Any]:
        rows = real(root)
        return [*rows[:-1], type(rows[-1])(date(2025, 6, 17), rows[-1].open, rows[-1].close)]

    monkeypatch.setattr(promotion, "read_sessions", leaky)
    asked: list[date] = []
    load = load_bars

    def spy(root: Path, symbol: str, start: date, end: date, **kw: Any) -> Any:
        assert "grant" not in kw
        asked.append(end)
        return load(root, symbol, start, end, **kw)

    monkeypatch.setattr(promotion, "load_bars", spy)
    promotion._warmup_bars(_ranged())
    assert asked == [date(2025, 6, 17)]
    with pytest.raises(HoldoutSealedError):
        load(promotion.LAKE_ROOT, "QQQ", date(2025, 6, 2), HOLDOUT_START)
