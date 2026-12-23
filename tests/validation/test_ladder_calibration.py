"""The calibrated pass cutoffs, what the forward test can detect, and what the ladder reads."""

from __future__ import annotations

import ast
import json
import math
from datetime import date, time
from pathlib import Path

import numpy as np
import pytest
from tests.ingest.test_lake_query_quality import session_bars
from tests.models.sims import simulate
from tests.validation.ladder_world import cutoffs

from kestrel_core.market_calendar import SessionSpec
from kestrel_ingest.bars import rows_to_table
from kestrel_ingest.lake import write_partition, write_sessions
from kestrel_models import FitError
from kestrel_validation import forecast_data, ladder, ladder_calibration
from kestrel_validation.forecast_power import effect_ratio, hit_rate
from kestrel_validation.forecast_stats import TestResult, diebold_mariano
from kestrel_validation.ladder_calibration import (
    SESSIONS,
    calibrated_p,
    fast_walk,
    load_cutoffs,
    simulate_null,
)


def test_the_stored_cutoffs_match_the_ladder_and_hold_the_false_pass_rate() -> None:
    c = load_cutoffs()
    assert (c.window, c.refit, c.symbols) == (ladder.WINDOW, ladder.REFIT, len(ladder.SYMBOLS))
    assert c.sessions == SESSIONS
    assert {(p.small, p.large) for p in c.pairs} == ladder.NESTED
    for p in c.pairs:
        assert p.reps >= 200, p
        assert p.false_pass <= 0.05, p  # measured on simulations the cutoff never saw
        assert p.t_025 >= p.t_05, p


def test_missing_cutoffs_or_other_settings_stop_the_ladder(tmp_path: Path) -> None:
    with pytest.raises(FitError, match="unusable"):
        load_cutoffs(tmp_path / "none.json")
    s = [simulate(i, "constant", 900, f"S{i}") for i in range(4)]
    for bad in (cutoffs(750, 50, 2377, 4), cutoffs(750, 21, 900, 4), cutoffs(750, 50, 900, 3)):
        with pytest.raises(FitError, match="calibrate again"):
            ladder.run_ladder(ladder.DIRECTION, s, window=750, refit=50, cutoffs=bad)


def test_calibrated_p_needs_the_cutoff_and_a_lower_mean_loss() -> None:
    c = cutoffs(1, 1, 1, 1, t_05=-0.5, t_025=0.4).pair("garch11", "gjr_garch")

    def p(t: float, mean: float) -> float:
        return calibrated_p(TestResult("diebold_mariano", 100, mean, t, 0.3), c)

    assert (p(-0.6, -0.1), p(0.2, 0.1), p(0.5, 0.1)) == (1.0, 0.05, 0.025)
    assert p(-0.2, -0.1) == 1.0  # over a cutoff below zero, but the loss is higher


def test_a_calibration_of_another_statistic_cannot_load(tmp_path: Path) -> None:
    """The Clark-West cutoffs of the first run must never judge a QLIKE test."""
    old = cutoffs(1, 1, 1, 1).model_dump(mode="json")
    f = tmp_path / "c.json"
    for bad in ({**old, "statistic": "clark_west"},
                {k: v for k, v in old.items() if k != "statistic"}):  # fmt: skip
        f.write_text(json.dumps(bad))
        with pytest.raises(FitError, match="unusable"):
            load_cutoffs(f)


@pytest.mark.parametrize("name", ["ewma", "garch11", "gjr_garch", "momentum"])
def test_the_calibration_runs_the_ladders_own_forecasts(name: str) -> None:
    s = simulate(4, "gjr", 800)
    want = ladder.walk(name, s, 700, 50).forecasts
    assert fast_walk(name, s, 700, 50) == pytest.approx(want, rel=1e-12)


def test_simulated_nulls_have_the_true_models_conditional_mean() -> None:
    series = simulate_null("garch_fat_tails", (1,), 6000)
    ratios = []
    for s in series:
        v = 1.0
        for r, rv in zip(s.ret, s.rv, strict=True):
            ratios.append(rv / v)
            v = 0.02 + 0.06 * r * r + 0.92 * v
    assert np.mean(ratios) == pytest.approx(1.0, abs=0.03)
    assert np.corrcoef(series[0].ret, series[1].ret)[0, 1] == pytest.approx(0.3, abs=0.06)


def test_detectable_hit_rate_is_found_four_times_in_five() -> None:
    """The formula against the real test, on simulated correct/incorrect calls."""
    n, a = 250, 0.005
    h = hit_rate(n, a, 4)
    rng = np.random.default_rng(3)
    found = 0
    for _ in range(400):
        right = rng.random((n, 4)) < h
        mine = np.where(right, (1 - h) ** 2, h**2).mean(axis=1)
        found += diebold_mariano([0.25] * n, mine.tolist()).p < a
    assert found / 400 == pytest.approx(0.8, abs=0.06)
    assert hit_rate(n, a, 1) > h
    assert effect_ratio(60, a) > effect_ratio(250, a)
    assert not math.isnan(h)


# ------------------------------------------------------------- what is read
def _lake(root: Path, day: date, price: float) -> None:
    write_sessions(root, [SessionSpec(day, time(9, 30), time(16, 0))])
    write_partition(root, "QQQ", day.year, rows_to_table(session_bars(day, price=price)))


def test_the_ladder_reads_only_the_research_lake_before_the_holdout(tmp_path: Path) -> None:
    lake = tmp_path / "lake"
    days = [date(2025, 6, 16), date(2025, 6, 17), date(2025, 6, 18), date(2026, 12, 21)]
    write_sessions(lake, [SessionSpec(d, time(9, 30), time(16, 0)) for d in days])
    rows = [r for d, p in zip(days, (100.0, 101.0, 500.0, 900.0), strict=True)
            for r in session_bars(d, price=p)]  # fmt: skip
    for y in (2025, 2026):
        write_partition(lake, "QQQ", y, rows_to_table([r for r in rows if r["ts"].year == y]))
    s = ladder.load_daily("QQQ", lake)
    assert s.days == (date(2025, 6, 17),)  # sealed and forward rows exist and are not seen
    assert abs(s.ret[0]) < 5


def test_the_ladder_refuses_a_lake_with_sealed_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _lake(tmp_path, date(2025, 6, 18), 100)
    monkeypatch.setattr(ladder, "RESEARCH_LAKE", tmp_path)
    monkeypatch.setattr(ladder, "load_cutoffs", lambda: None)
    with pytest.raises(SystemExit, match="sealed rows"):
        ladder.main([])


def _modules(path: str | None) -> set[str]:
    assert path is not None
    tree = ast.parse(Path(path).read_text())
    return {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}


def test_the_ladder_cannot_reach_forward_or_holdout_data() -> None:
    assert Path("data/lake") == ladder.RESEARCH_LAKE
    lake = {m for m in _modules(ladder.__file__) if m.startswith("kestrel_lake")}
    assert lake == {"kestrel_lake.holdout", "kestrel_lake.reader", "kestrel_lake.split"}
    assert "issue_grant" not in Path(ladder.__file__).read_text()
    assert not {m for m in _modules(ladder_calibration.__file__) if "lake" in m}


def test_forward_forecasts_read_only_the_forward_lane() -> None:
    """Owner (F45): they never warm up on holdout, or research, bars."""
    lake = {m for m in _modules(forecast_data.__file__) if m.startswith("kestrel_lake")}
    assert lake == {"kestrel_lake.forward"}
