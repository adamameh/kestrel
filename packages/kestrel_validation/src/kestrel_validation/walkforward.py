"""Purged walk-forward evaluation: pick the in-sample best variant on each fold's
training sessions, score it on the fold's test sessions, and stitch the test
returns into one out-of-sample series."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from kestrel_validation.selection import ReturnMatrix, best_variant, check_matrix, take
from kestrel_validation.splits import Fold, check_no_overlap
from kestrel_validation.stats import sharpe_or_zero

__all__ = ["WalkForwardResult", "walk_forward"]


@dataclass(frozen=True)
class WalkForwardResult:
    choices: tuple[str, ...]  # selected variant per fold
    is_sharpes: tuple[float, ...]  # its in-sample Sharpe per fold
    oos_sharpes: tuple[float, ...]  # its out-of-sample Sharpe per fold
    oos_returns: tuple[float, ...]  # test returns of all folds, in order
    oos_sharpe: float


def walk_forward(
    matrix: ReturnMatrix,
    folds: Sequence[Fold],
    *,
    intervals: Sequence[tuple[int, int]] | None = None,
) -> WalkForwardResult:
    """``intervals``: (entry, exit) session index of every trade of every variant;
    when given, each fold is checked with ``check_no_overlap`` (raises)."""
    n = check_matrix(matrix)
    if not folds:
        raise ValueError("no folds")
    last = -1
    for f in folds:
        if min(f.train) < 0 or min(f.test) < 0 or max(f.test) >= n or max(f.train) >= n:
            raise ValueError("fold index (train or test) outside the series")
        if max(f.train) >= min(f.test):
            raise ValueError("walk-forward training must end before its test window")
        if intervals is not None:
            check_no_overlap(f, intervals)
        if min(f.test) <= last:
            raise ValueError("walk-forward test windows must move forward without overlap")
        last = max(f.test)
    choices, is_sr, oos_sr, oos = [], [], [], []
    for f in folds:
        v = best_variant(matrix, f.train)
        choices.append(v)
        is_sr.append(sharpe_or_zero(take(matrix[v], f.train)))
        test = take(matrix[v], f.test)
        oos_sr.append(sharpe_or_zero(test) if len(test) > 1 else 0.0)
        oos += test
    return WalkForwardResult(
        tuple(choices), tuple(is_sr), tuple(oos_sr), tuple(oos), sharpe_or_zero(oos)
    )
