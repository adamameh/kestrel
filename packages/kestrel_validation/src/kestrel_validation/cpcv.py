"""Combinatorial Purged Cross-Validation (Lopez de Prado, AFML ch. 12).

N contiguous session groups, k test groups per split: C(N, k) splits, and each
group is a test group in C(N-1, k-1) of them, giving that many full-length
out-of-sample paths. Path j takes, for every group g, the test returns of the
variant selected (in-sample best) on the j-th split that tests g.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from kestrel_validation.selection import ReturnMatrix, best_variant, check_matrix, take
from kestrel_validation.splits import Fold, check_no_overlap, contiguous_groups, cpcv_folds
from kestrel_validation.stats import sharpe_or_zero

__all__ = ["CpcvResult", "cpcv"]


@dataclass(frozen=True)
class CpcvResult:
    folds: tuple[Fold, ...]
    choices: tuple[str, ...]  # selected variant per split
    path_returns: tuple[tuple[float, ...], ...]
    path_sharpes: tuple[float, ...]

    @property
    def n_paths(self) -> int:
        return len(self.path_returns)

    @property
    def mean_path_sharpe(self) -> float:
        return math.fsum(self.path_sharpes) / len(self.path_sharpes)

    @property
    def share_positive_paths(self) -> float:
        return sum(s > 0 for s in self.path_sharpes) / len(self.path_sharpes)


def cpcv(  # noqa: PLR0913 - keyword-only split description
    matrix: ReturnMatrix,
    *,
    n_groups: int,
    k_test: int,
    purge: int,
    embargo: int,
    intervals: Sequence[tuple[int, int]] | None = None,
) -> CpcvResult:
    """``intervals``: trade (entry, exit) session indices; when given, every split
    is checked with ``check_no_overlap`` (raises)."""
    n = check_matrix(matrix)
    folds = cpcv_folds(n, n_groups=n_groups, k_test=k_test, purge=purge, embargo=embargo)
    if intervals is not None:
        for f in folds:
            check_no_overlap(f, intervals)
    choices = [best_variant(matrix, f.train) for f in folds]
    groups = contiguous_groups(n, n_groups)
    n_paths = math.comb(n_groups - 1, k_test - 1)
    by_group: dict[int, list[int]] = {g: [] for g in range(n_groups)}
    for si, f in enumerate(folds):
        for g in f.test_groups:
            by_group[g].append(si)
    assert all(len(v) == n_paths for v in by_group.values())  # noqa: S101 - combinatorics
    paths = []
    for p in range(n_paths):
        series: list[float] = []
        for g in range(n_groups):
            series += take(matrix[choices[by_group[g][p]]], groups[g])
        paths.append(tuple(series))
    return CpcvResult(
        tuple(folds), tuple(choices), tuple(paths), tuple(sharpe_or_zero(p) for p in paths)
    )
