"""Whole 4B pipeline on synthetic bars through the REAL engine (known answers):
spec grid -> run_trial (registry) -> per-session returns -> walk-forward, CPCV,
PBO and DSR with the registry's family and global counts.

Planted: a +0.6 bp/minute drift from minute 20 to 30 of every session; only the
windows near it (of ten) carry the edge.
Noise: the same random walk with no drift."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from tests.validation.helpers import GRID, World, grid_specs, register, registry

from kestrel_validation import trials
from kestrel_validation.cpcv import cpcv
from kestrel_validation.dsr import DsrReport
from kestrel_validation.harness import dsr_for
from kestrel_validation.pbo import pbo
from kestrel_validation.splits import purge_embargo, trade_intervals, walk_forward_folds
from kestrel_validation.trials import TrialRegistry
from kestrel_validation.walkforward import walk_forward

pytestmark = pytest.mark.slow

N_SESSIONS = 200
DRIFT = 0.00006


@pytest.fixture
def fresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> object:
    """Each pipeline run gets its own governance registry (one world per seed)."""

    class Fresh:
        n = 0

        def __call__(self) -> None:
            self.n += 1
            monkeypatch.setattr(trials, "GOVERNANCE_DIR", tmp_path / f"world-{self.n}")

    return Fresh()


def _pipeline(seed: int, drift: float) -> tuple[TrialRegistry, dict[str, float], DsrReport]:
    reg, _ = registry()
    register(reg)
    w = World(seed, N_SESSIONS, drift=drift)
    specs = grid_specs()
    outcomes = {s.strategy_id: w.trial(s) for s in specs}
    matrix = {k: list(o.returns) for k, o in outcomes.items()}
    intervals = [iv for o in outcomes.values() for iv in trade_intervals(o.result.trades, w.days)]
    purge, embargo = purge_embargo(specs)
    folds = walk_forward_folds(N_SESSIONS, train_len=60, test_len=35, purge=purge, embargo=embargo)
    wf = walk_forward(matrix, folds, intervals=intervals)
    cv = cpcv(matrix, n_groups=6, k_test=2, purge=purge, embargo=embargo, intervals=intervals)
    p = pbo(matrix, n_blocks=8)
    best = max(matrix, key=lambda k: sum(matrix[k]))
    rep = dsr_for(next(s for s in specs if s.strategy_id == best), matrix[best])
    stats = {
        "wf_oos_sharpe": wf.oos_sharpe,
        "cpcv_mean": cv.mean_path_sharpe,
        "cpcv_positive": cv.share_positive_paths,
        "pbo": p.pbo,
    }
    return reg, stats, rep


def test_planted_edge_is_detected_end_to_end(fresh: Any) -> None:
    for seed in (1, 2):
        fresh()
        reg, st, rep = _pipeline(seed, DRIFT)
        assert reg.trial_count() == len(GRID)
        assert st["wf_oos_sharpe"] > 0.15, st
        assert st["cpcv_positive"] == 1.0, st
        assert st["pbo"] < 0.1, st
        assert rep.conservative_dsr > 0.95, rep


def test_pure_noise_does_not_pass_end_to_end(fresh: Any) -> None:
    """Pass = PBO < 0.1 AND conservative DSR > 0.95 (synthetic thresholds only; the
    real gates are 4D). Calibration over many seeds is in the matrix tests; here
    the real engine path must not manufacture an edge."""
    for seed in (1, 2, 3):
        fresh()
        _, st, rep = _pipeline(seed, 0.0)
        assert not (st["pbo"] < 0.1 and rep.conservative_dsr > 0.95), (st, rep)
        assert rep.conservative_dsr < 0.95, rep
