"""Probability of Backtest Overfitting via CSCV (Bailey, Borwein, Lopez de Prado,
Zhu, 2014).

Split the sessions into S contiguous blocks (S even). For each of the C(S, S/2)
ways to pick half the blocks as in-sample: take the in-sample best variant, find
its relative rank w in the out-of-sample Sharpes (rank / (M + 1), ties averaged),
and record logit = ln(w / (1 - w)). PBO = share of logits <= 0, i.e. how often
the in-sample winner is at or below the out-of-sample median.

Blocks are equal-sized: the first ``T mod S`` sessions are dropped (reported).
CSCV is not purged here; with intraday strategies (holding period one session)
the label of a session never crosses a block boundary (DECISIONS.md).
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Sequence
from dataclasses import dataclass

from kestrel_validation.selection import ReturnMatrix, check_matrix

__all__ = ["PboResult", "pbo"]


@dataclass(frozen=True)
class PboResult:
    pbo: float
    logits: tuple[float, ...]
    n_blocks: int
    n_variants: int
    dropped_sessions: int


def _sr(n: int, s: float, ss: float) -> float:
    m = s / n
    var = (ss - n * m * m) / (n - 1)
    if var <= 1e-12 * (ss / n):  # flat series (rounding-safe)
        return 0.0 if m == 0 else math.copysign(math.inf, m)
    return m / math.sqrt(var)


def _rank(values: Sequence[float], target: int) -> float:
    """1-based ascending rank of values[target], ties averaged."""
    v = values[target]
    below = sum(x < v for x in values)
    equal = sum(x == v for x in values)
    return below + (equal + 1) / 2


def pbo(matrix: ReturnMatrix, *, n_blocks: int = 10) -> PboResult:
    t = check_matrix(matrix, min_variants=2)
    if n_blocks < 2 or n_blocks % 2:
        raise ValueError("n_blocks must be even and >= 2")
    size, drop = divmod(t, n_blocks)
    if size < 2:
        raise ValueError("fewer than 2 sessions per block")
    names = sorted(matrix)
    stats = []  # per variant, per block: (n, sum, sumsq)
    for name in names:
        xs = matrix[name][drop:]
        blocks = [xs[b * size : (b + 1) * size] for b in range(n_blocks)]
        stats.append([(len(bl), math.fsum(bl), math.fsum(x * x for x in bl)) for bl in blocks])
    m = len(names)
    logits = []
    for combo in itertools.combinations(range(n_blocks), n_blocks // 2):
        ins = set(combo)
        is_sr, oos_sr = [], []
        for st in stats:
            a = [st[b] for b in range(n_blocks) if b in ins]
            o = [st[b] for b in range(n_blocks) if b not in ins]
            is_sr.append(_sr(sum(x[0] for x in a), sum(x[1] for x in a), sum(x[2] for x in a)))
            oos_sr.append(_sr(sum(x[0] for x in o), sum(x[1] for x in o), sum(x[2] for x in o)))
        best = max(range(m), key=lambda i: (is_sr[i], -i))  # ties: first by name
        w = _rank(oos_sr, best) / (m + 1)
        logits.append(math.log(w / (1 - w)))
    share = sum(lg <= 0 for lg in logits) / len(logits)
    return PboResult(share, tuple(logits), n_blocks, m, drop)
