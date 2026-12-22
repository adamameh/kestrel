"""Phase 4C: block bootstrap of per-session P&L."""

from __future__ import annotations

import itertools
import random

import pytest

from kestrel_validation.bootstrap import BootstrapSettings, block_bootstrap, bootstrap_paths
from kestrel_validation.stats import compounded_return, max_drawdown, mean, quantile


def _lag1(xs: list[float]) -> float:
    m = mean(xs)
    num = sum((a - m) * (b - m) for a, b in itertools.pairwise(xs))
    den = sum((x - m) ** 2 for x in xs)
    return num / den


def _ar1(n: int, phi: float, seed: int) -> list[float]:
    rng, x, out = random.Random(seed), 0.0, []
    for _ in range(n):
        x = phi * x + rng.gauss(0, 0.01)
        out.append(x)
    return out


def test_stats_helpers_known_values() -> None:
    assert compounded_return([0.1, -0.1]) == pytest.approx(-0.01)
    assert max_drawdown([0.1, -0.5, 0.2]) == pytest.approx(0.5)
    assert max_drawdown([0.01, 0.02]) == 0.0
    assert quantile([1.0, 2.0, 3.0, 4.0], 0.5) == 2.5
    assert quantile([5.0], 0.95) == 5.0


def test_paths_keep_length_and_reuse_only_observed_values() -> None:
    xs = [float(i) for i in range(30)]
    paths = bootstrap_paths(xs, block=7, n_paths=50, rng=random.Random(1))
    assert all(len(p) == 30 for p in paths)
    assert all(set(p) <= set(xs) for p in paths)


def test_blocks_are_circular_runs_of_consecutive_sessions() -> None:
    xs = [float(i) for i in range(10)]
    for p in bootstrap_paths(xs, block=5, n_paths=20, rng=random.Random(3)):
        for j in range(0, 10, 5):
            blk = p[j : j + 5]
            assert all((b - a) % 10 == 1 for a, b in itertools.pairwise(blk))


def test_block_bootstrap_keeps_autocorrelation_iid_destroys_it() -> None:
    xs = _ar1(1000, 0.6, seed=4)
    assert _lag1(xs) > 0.5
    iid = bootstrap_paths(xs, block=1, n_paths=30, rng=random.Random(5))
    blk = bootstrap_paths(xs, block=50, n_paths=30, rng=random.Random(5))
    assert abs(mean([_lag1(p) for p in iid])) < 0.1
    assert mean([_lag1(p) for p in blk]) > 0.45


def test_same_seed_same_report_and_default_blocks_are_5_10_20() -> None:
    xs = _ar1(300, 0.2, seed=6)
    s = BootstrapSettings(seed=9, n_paths=100)
    assert s.block_sizes == (5, 10, 20)
    assert BootstrapSettings(seed=1).n_paths == 2000
    a, b = block_bootstrap(xs, s), block_bootstrap(xs, s)
    assert [r.as_json() for r in a] == [r.as_json() for r in b]
    assert [r.block for r in a] == [5, 10, 20]
    for r in a:
        assert r.max_drawdown.p05 <= r.max_drawdown.p50 <= r.max_drawdown.p95
        assert r.observed_total_return == pytest.approx(compounded_return(xs))
    other = block_bootstrap(xs, BootstrapSettings(seed=10, n_paths=100))
    assert [r.as_json() for r in other] != [r.as_json() for r in a]


@pytest.mark.parametrize("bad", [(), (0,), (5, 5)])
def test_bad_block_sizes_are_rejected(bad: tuple[int, ...]) -> None:
    with pytest.raises(ValueError, match="block_sizes"):
        BootstrapSettings(seed=1, block_sizes=bad)


def test_block_longer_than_series_is_rejected() -> None:
    with pytest.raises(ValueError, match="block"):
        bootstrap_paths([0.0, 0.1, 0.2], block=4, n_paths=1, rng=random.Random(0))
