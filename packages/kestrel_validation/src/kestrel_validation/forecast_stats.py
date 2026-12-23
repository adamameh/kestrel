"""Forecast losses and out-of-sample comparison tests (Phase 5A.2).

Governance-owned, so no model supplies its own judge (rule 12). All p-values are
one-sided: small means the CHALLENGER is better than the incumbent.

* ``diebold_mariano``  mean loss difference with a Newey-West variance. Under a nested
  null the statistic is not normal: the ladder then uses calibrated cutoffs, not p.
* ``clark_west``       for nested pairs; not used by the ladder. Squared error only: it removes the
  noise the larger model adds by estimating parameters that are truly zero. There
  is no QLIKE version.
* ``hac_wald_screen``  5B helper: does a new signal add to known ones IN SAMPLE? A
  screen, never evidence. It uses ``wald_test``: statsmodels' ``compare_f_test``
  ignores a HAC covariance (it only warns). Checked 2026-12-22 on 500 simulated true
  nulls with AR(0.7) data: compare_f_test rejected 27% at the 5% level, Wald 6.8%.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

import numpy as np
import statsmodels.api as sm
from scipy import stats as sps

__all__ = [
    "TestResult",
    "brier",
    "clark_west",
    "diebold_mariano",
    "hac_wald_screen",
    "holm",
    "log_loss",
    "nw_lags",
    "qlike",
    "squared_error",
]

MIN_OBS: Final = 30


@dataclass(frozen=True)
class TestResult:
    __test__ = False  # not a pytest class

    test: str
    n: int
    mean: float  # average improvement of the challenger (> 0 is better)
    t: float
    p: float


def brier(p: float, y: bool) -> float:
    return (p - y) ** 2


def log_loss(p: float, y: bool) -> float:
    return -math.log(p if y else 1 - p)


def squared_error(f: float, y: float) -> float:
    return (f - y) ** 2


def qlike(f: float, rv: float) -> float:
    """rv/f - log(rv/f) - 1: zero for a perfect forecast, robust to a noisy proxy."""
    if f <= 0 or rv <= 0:
        raise ValueError("QLIKE needs positive variances")
    x = rv / f
    return x - math.log(x) - 1


def nw_lags(n: int) -> int:
    """Newey-West rule of thumb: floor(4 (n/100)^(2/9))."""
    return math.floor(4 * math.pow(n / 100, 2 / 9))


def _hac_mean(name: str, d: Sequence[float]) -> TestResult:
    n = len(d)
    if n < MIN_OBS:
        raise ValueError(f"{name}: {n} observations, needs {MIN_OBS}")
    if not all(math.isfinite(x) for x in d):
        raise ValueError(f"{name}: non-finite loss")
    m = math.fsum(d) / n
    u = [x - m for x in d]
    lags = nw_lags(n)
    var = math.fsum(x * x for x in u)
    for k in range(1, lags + 1):
        cov = math.fsum(u[i] * u[i - k] for i in range(k, n))
        var += 2 * (1 - k / (lags + 1)) * cov
    if var <= 1e-24 * n:  # identical forecasts: no evidence either way
        return TestResult(name, n, m, 0.0, 1.0)
    t = m / (math.sqrt(var / (n - 1)) / math.sqrt(n))
    return TestResult(name, n, m, t, float(sps.t.sf(t, n - 1)))


def diebold_mariano(incumbent: Sequence[float], challenger: Sequence[float]) -> TestResult:
    """Losses per period, already averaged across symbols."""
    d = [a - b for a, b in zip(incumbent, challenger, strict=True)]
    return _hac_mean("diebold_mariano", d)


def clark_west(
    y: Sequence[Sequence[float]],
    small: Sequence[Sequence[float]],
    large: Sequence[Sequence[float]],
) -> TestResult:
    """Outcome and the two forecasts as [period][symbol]; averaged over symbols first,
    because symbols on one day are not independent."""
    d = []
    for ys, ss, ls in zip(y, small, large, strict=True):
        adj = [(a - s) ** 2 - ((a - g) ** 2 - (s - g) ** 2)
               for a, s, g in zip(ys, ss, ls, strict=True)]  # fmt: skip
        d.append(math.fsum(adj) / len(adj))
    return _hac_mean("clark_west", d)


def holm(ps: Sequence[float], alpha: float) -> list[bool]:
    """Holm step-down: True where the null is rejected at family-wise ``alpha``."""
    out = [False] * len(ps)
    for rank, i in enumerate(sorted(range(len(ps)), key=lambda j: ps[j])):
        if not ps[i] <= alpha / (len(ps) - rank):
            break
        out[i] = True
    return out


def hac_wald_screen(
    y: Sequence[float], known: Sequence[Sequence[float]], new: Sequence[Sequence[float]]
) -> float:
    """p-value that all ``new`` columns have zero coefficients beside ``known`` ones."""
    k, m = np.asarray(known, dtype=float), np.asarray(new, dtype=float)
    if k.ndim != 2 or m.ndim != 2:
        raise ValueError("known and new are [period][signal]")
    x = np.column_stack([np.ones(len(k)), k, m])
    if np.linalg.matrix_rank(x) < x.shape[1]:
        raise ValueError("the new signal is a linear combination of known ones")
    fit = sm.OLS(np.asarray(y, dtype=float), x).fit(
        cov_type="HAC", cov_kwds={"maxlags": nw_lags(len(k)), "use_correction": True}
    )
    r = np.eye(x.shape[1])[1 + k.shape[1] :]
    return float(fit.wald_test(r, use_f=True, scalar=True).pvalue)
