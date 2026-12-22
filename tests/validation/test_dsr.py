"""Deflated Sharpe: formulas checked against simulation (known answers), not
against numbers copied from the papers."""

from __future__ import annotations

import math
import random
import statistics

import pytest
from tests.validation.synth import noise_matrix, planted_matrix

from kestrel_validation.dsr import (
    deflated_sharpe,
    expected_max_sharpe,
    probabilistic_sharpe,
    sharpe_variance_floor,
)
from kestrel_validation.stats import kurtosis, sharpe, skewness


def test_moments_of_a_known_series() -> None:
    xs = [1.0, 2.0, 3.0, 4.0, 10.0]
    assert sharpe(xs) == pytest.approx(statistics.mean(xs) / statistics.stdev(xs))
    m = statistics.mean(xs)
    m2 = sum((x - m) ** 2 for x in xs) / 5
    assert skewness(xs) == pytest.approx(sum((x - m) ** 3 for x in xs) / 5 / m2**1.5)
    assert kurtosis(xs) == pytest.approx(sum((x - m) ** 4 for x in xs) / 5 / m2**2)
    assert sharpe([0.0, 0.0, 0.0]) is None


@pytest.mark.slow
def test_expected_max_sharpe_matches_simulated_max_of_noise() -> None:
    """E[max SR] of N independent noise strategies ~ the closed form with V = 1/T."""
    n, t, reps = 40, 250, 300
    rng = random.Random(7)
    maxes = []
    for _ in range(reps):
        best = -math.inf
        for _ in range(n):
            xs = [rng.gauss(0, 1) for _ in range(t)]
            best = max(best, statistics.mean(xs) / statistics.stdev(xs))
        maxes.append(best)
    simulated = statistics.mean(maxes)
    formula = expected_max_sharpe(n, 1 / t)
    assert simulated == pytest.approx(formula, rel=0.08), (simulated, formula)


def test_psr_is_calibrated_under_the_null() -> None:
    """For one noise strategy, P(PSR(0) > 0.95) ~ 5%."""
    rng = random.Random(11)
    t, reps, hits = 250, 2000, 0
    for _ in range(reps):
        xs = [rng.gauss(0, 1) for _ in range(t)]
        sr, g3, g4 = sharpe(xs), skewness(xs), kurtosis(xs)
        assert sr is not None
        assert g3 is not None
        assert g4 is not None
        hits += probabilistic_sharpe(sr, 0.0, t, g3, g4) > 0.95
    assert 0.03 <= hits / reps <= 0.07


def test_benchmark_grows_with_trials_and_one_trial_has_none() -> None:
    v = 0.004
    assert expected_max_sharpe(1, v) == 0.0
    vals = [expected_max_sharpe(n, v) for n in (2, 10, 100, 1000)]
    assert vals == sorted(vals)
    assert vals[0] > 0
    with pytest.raises(ValueError, match="n_trials"):
        expected_max_sharpe(0, v)


def test_more_trials_lower_dsr() -> None:
    xs = planted_matrix(3, m=1, t=400, sr=0.15)["v00"]
    dsrs = [
        deflated_sharpe(xs, family_trials=n, family_sharpes=[], global_trials=n,
                        global_sharpes=[]).family.dsr
        for n in (1, 5, 50, 500)
    ]  # fmt: skip
    assert dsrs == sorted(dsrs, reverse=True)
    assert dsrs[0] > dsrs[-1] + 0.05


def test_variance_floor_applies_when_trials_agree() -> None:
    xs = planted_matrix(4, m=1, t=300, sr=0.1)["v00"]
    rep = deflated_sharpe(xs, family_trials=10, family_sharpes=[0.1] * 10,
                          global_trials=10, global_sharpes=[0.1] * 10)  # fmt: skip
    assert rep.family.sr_variance == pytest.approx(sharpe_variance_floor(300))


def test_report_carries_family_and_global_and_conservative_is_min() -> None:
    xs = planted_matrix(5, m=1, t=500, sr=0.2)["v00"]
    rep = deflated_sharpe(xs, family_trials=3, family_sharpes=[0.0, 0.05, 0.1],
                          global_trials=300, global_sharpes=[0.0, 0.05, 0.1, -0.05])  # fmt: skip
    assert rep.family.n_trials == 3
    assert rep.global_.n_trials == 300
    assert rep.global_.dsr < rep.family.dsr
    assert rep.conservative_dsr == rep.global_.dsr
    with pytest.raises(ValueError, match="exceeds"):
        deflated_sharpe(xs, family_trials=5, family_sharpes=[], global_trials=4,
                        global_sharpes=[])  # fmt: skip


def _best_dsr(matrix: dict[str, list[float]]) -> float:
    """DSR of the in-sample best variant, deflated by all M trials."""
    srs = {k: sharpe(v) or 0.0 for k, v in matrix.items()}
    best = max(srs, key=lambda k: srs[k])
    n = len(matrix)
    rep = deflated_sharpe(matrix[best], family_trials=n, family_sharpes=list(srs.values()),
                          global_trials=n, global_sharpes=list(srs.values()))  # fmt: skip
    return rep.conservative_dsr


def test_pure_noise_does_not_pass_dsr() -> None:
    """Known answer: best of 20 noise strategies. False-pass rate at DSR > 0.95
    must stay near the nominal 5% (bound 10%) over 200 seeds."""
    passes = sum(_best_dsr(noise_matrix(s, m=20, t=500)) > 0.95 for s in range(200))
    assert passes / 200 <= 0.10, passes


def test_planted_edge_is_detected_by_dsr() -> None:
    """Known answer: one variant with true per-session Sharpe 0.30 among 20.
    (Measured power at 0.25 was 94/100: the planted variant itself raises the
    variance of trial Sharpes and so the benchmark. Reported, not tuned away.)"""
    hits = sum(_best_dsr(planted_matrix(s, m=20, t=500, sr=0.30)) > 0.95 for s in range(100))
    assert hits / 100 >= 0.95, hits
