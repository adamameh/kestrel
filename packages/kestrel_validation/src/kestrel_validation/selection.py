"""Variant selection and the return matrix shared by walk-forward, CPCV and PBO.

A return matrix maps a variant id (one parameter set of one family, i.e. one
trial) to its per-session returns over the same session list. Selection is
in-sample best Sharpe; ties break by variant id so results are deterministic.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from kestrel_validation.stats import sharpe_or_zero

__all__ = ["ReturnMatrix", "best_variant", "check_matrix", "take"]

ReturnMatrix = Mapping[str, Sequence[float]]


def check_matrix(matrix: ReturnMatrix, *, min_variants: int = 1) -> int:
    """Return the common series length; raise on ragged or too-small input."""
    if len(matrix) < min_variants:
        raise ValueError(f"need at least {min_variants} variants")
    lengths = {len(v) for v in matrix.values()}
    if len(lengths) != 1:
        raise ValueError("variants have different lengths")
    return lengths.pop()


def take(xs: Sequence[float], idx: Sequence[int]) -> list[float]:
    return [xs[i] for i in idx]


def best_variant(matrix: ReturnMatrix, idx: Sequence[int]) -> str:
    return max(sorted(matrix), key=lambda v: sharpe_or_zero(take(matrix[v], idx)))
