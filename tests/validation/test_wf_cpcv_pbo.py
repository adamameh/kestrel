"""Walk-forward, CPCV and PBO against synthetic matrices with known answers:
pure noise must not pass; a planted edge must be detected."""

from __future__ import annotations

import math
import statistics

import pytest
from tests.validation.synth import noise_matrix, planted_matrix

from kestrel_validation.cpcv import cpcv
from kestrel_validation.pbo import pbo
from kestrel_validation.splits import Fold, walk_forward_folds
from kestrel_validation.walkforward import walk_forward

M, T = 12, 400


def _wf(matrix: dict[str, list[float]]) -> float:
    folds = walk_forward_folds(T, train_len=100, test_len=50, purge=1, embargo=1)
    return walk_forward(matrix, folds).oos_sharpe


def test_walk_forward_on_noise_is_zero_on_average() -> None:
    oos = [_wf(noise_matrix(s, m=M, t=T)) for s in range(60)]
    assert abs(statistics.mean(oos)) < 0.03  # in-sample selection buys nothing OOS
    # Known answer: OOS Sharpe of noise has sd ~ 1/sqrt(n_oos); few seeds clear 2 sd.
    n_oos = 6 * 50
    assert sum(x > 2 / math.sqrt(n_oos) for x in oos) <= 6


def test_walk_forward_finds_the_planted_variant() -> None:
    """Measured (200 seeds, true SR 0.3 among 12): v00 picked in 88% of folds, OOS
    Sharpe beyond 2 sd in 91% of seeds. Walk-forward alone is not a 100% detector."""
    folds = walk_forward_folds(T, train_len=100, test_len=50, purge=1, embargo=1)
    res = [walk_forward(planted_matrix(s, m=M, t=T, sr=0.3), folds) for s in range(100)]
    picked = statistics.mean(r.choices.count("v00") / len(folds) for r in res)
    significant = sum(r.oos_sharpe > 2 / math.sqrt(len(r.oos_returns)) for r in res)
    assert picked >= 0.8
    assert significant >= 85
    assert statistics.mean(r.oos_sharpe for r in res) > 0.2


def test_walk_forward_rejects_overlapping_or_backward_tests() -> None:
    m = noise_matrix(0, m=2, t=50)
    with pytest.raises(ValueError, match="step"):
        walk_forward_folds(50, train_len=10, test_len=10, purge=0, embargo=0, step=5)
    folds = walk_forward_folds(50, train_len=10, test_len=10, purge=0, embargo=0)
    with pytest.raises(ValueError, match="forward"):
        walk_forward(m, [folds[1], folds[0]])
    bad = Fold(train=tuple(range(30, 40)), test=tuple(range(10, 20)))  # training after test
    with pytest.raises(ValueError, match="training must end"):
        walk_forward(m, [bad])


def test_cpcv_paths_are_full_length_and_cover_every_group() -> None:
    m = noise_matrix(1, m=4, t=120)
    res = cpcv(m, n_groups=6, k_test=2, purge=1, embargo=1)
    assert len(res.folds) == math.comb(6, 2)
    assert res.n_paths == math.comb(5, 1)
    assert all(len(p) == 120 for p in res.path_returns)


def test_cpcv_on_noise_is_zero_on_average_and_finds_the_plant() -> None:
    noise = [cpcv(noise_matrix(s, m=M, t=T), n_groups=6, k_test=2, purge=1, embargo=1)
             for s in range(30)]  # fmt: skip
    assert abs(statistics.mean(r.mean_path_sharpe for r in noise)) < 0.03
    for s in range(15):
        r = cpcv(planted_matrix(s, m=M, t=T, sr=0.3), n_groups=6, k_test=2, purge=1, embargo=1)
        assert r.share_positive_paths == 1.0
        assert r.mean_path_sharpe > 0.15


def test_pbo_on_noise_is_about_one_half() -> None:
    """Known answer: with no skill the IS winner's OOS rank is uniform, PBO ~ 0.5."""
    vals = [pbo(noise_matrix(s, m=M, t=T), n_blocks=8).pbo for s in range(300)]
    assert 0.45 <= statistics.mean(vals) <= 0.55
    # The low tail is not a calibrated test size (CSCV splits are correlated).
    # Measured 3% below 0.1 over these seeds; a PBO-only gate would be weak.
    assert sum(v < 0.1 for v in vals) / len(vals) <= 0.05


def test_pbo_on_a_planted_edge_is_low() -> None:
    vals = [pbo(planted_matrix(s, m=M, t=T, sr=0.3), n_blocks=8).pbo for s in range(30)]
    assert max(vals) < 0.1


def test_pbo_reports_dropped_sessions_and_validates_input() -> None:
    res = pbo(noise_matrix(2, m=3, t=103), n_blocks=10)
    assert res.dropped_sessions == 3
    assert len(res.logits) == math.comb(10, 5)
    with pytest.raises(ValueError, match="even"):
        pbo(noise_matrix(2, m=3, t=100), n_blocks=7)
    with pytest.raises(ValueError, match="at least 2"):
        pbo(noise_matrix(2, m=1, t=100))
    with pytest.raises(ValueError, match="lengths"):
        pbo({"a": [0.0] * 10, "b": [0.0] * 11})


def test_pbo_with_flat_variants_is_defined() -> None:
    """Variants with no trades (all-zero returns) rank as Sharpe 0, not NaN."""
    m = noise_matrix(3, m=3, t=80)
    m["flat"] = [0.0] * 80
    res = pbo(m, n_blocks=4)
    assert all(math.isfinite(x) for x in res.logits)


def test_noise_rarely_passes_pbo_and_dsr_together() -> None:
    """Gates combine: noise passing PBO < 0.1 AND DSR > 0.95 (family = 12 trials)."""
    from kestrel_validation.dsr import deflated_sharpe  # noqa: PLC0415
    from kestrel_validation.stats import sharpe  # noqa: PLC0415

    both = 0
    for s in range(200):
        m = noise_matrix(s, m=M, t=T)
        srs = {k: sharpe(v) or 0.0 for k, v in m.items()}
        best = max(srs, key=lambda k: srs[k])
        rep = deflated_sharpe(m[best], family_trials=M, family_sharpes=list(srs.values()),
                              global_trials=M, global_sharpes=list(srs.values()))  # fmt: skip
        both += rep.conservative_dsr > 0.95 and pbo(m, n_blocks=8).pbo < 0.1
    assert both / 200 <= 0.02
