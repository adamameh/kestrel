"""Probabilistic and Deflated Sharpe Ratio (Bailey & Lopez de Prado, 2012/2014).

PSR(SR*) = Phi( (SR - SR*) * sqrt(T - 1) / sqrt(1 - g3*SR + (g4 - 1)/4 * SR^2) )
  with SR the per-period Sharpe of T observations, g3 skewness, g4 kurtosis (not
  excess).
E[max SR] over N trials = sqrt(V) * ((1 - g) * Z(1 - 1/N) + g * Z(1 - 1/(N e)))
  with V the variance of the trials' Sharpes, g the Euler-Mascheroni constant and
  Z the standard normal quantile.
DSR = PSR(SR* = E[max SR]).

Owner (Phase 4B): every report carries DSR at the FAMILY and the GLOBAL trial
count; promotion (4D) uses the more conservative (lower) one.

V floor (DECISIONS.md): V = max(variance of the registry's trial Sharpes,
1 / (T - 1)), the sampling variance of a Sharpe estimate under the null. Few or
near-duplicate trials cannot shrink the benchmark below what noise alone gives.
These formulas are checked against simulation in tests/validation/test_dsr.py,
not against numbers copied from the papers.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from statistics import NormalDist
from typing import Final

from kestrel_validation.stats import kurtosis, sharpe, skewness

__all__ = [
    "EULER_GAMMA",
    "DsrAtCount",
    "DsrReport",
    "deflated_sharpe",
    "expected_max_sharpe",
    "probabilistic_sharpe",
    "sharpe_variance_floor",
]

EULER_GAMMA: Final = 0.5772156649015329
_N = NormalDist()


def expected_max_sharpe(n_trials: int, sr_variance: float) -> float:
    if n_trials < 1:
        raise ValueError("n_trials must be >= 1")
    if sr_variance < 0:
        raise ValueError("variance must be >= 0")
    if n_trials == 1:
        return 0.0
    z1 = _N.inv_cdf(1 - 1 / n_trials)
    z2 = _N.inv_cdf(1 - 1 / (n_trials * math.e))
    return math.sqrt(sr_variance) * ((1 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)


def probabilistic_sharpe(
    sr: float, sr_benchmark: float, n_obs: int, skew: float, kurt: float
) -> float:
    if n_obs < 2:
        raise ValueError("need at least 2 observations")
    denom = 1 - skew * sr + (kurt - 1) / 4 * sr**2
    if denom <= 0:
        raise ValueError("non-positive Sharpe variance (moments inconsistent)")
    return _N.cdf((sr - sr_benchmark) * math.sqrt(n_obs - 1) / math.sqrt(denom))


def sharpe_variance_floor(n_obs: int) -> float:
    return 1.0 / (n_obs - 1)


@dataclass(frozen=True)
class DsrAtCount:
    n_trials: int
    sr_variance: float  # after the floor
    sr_benchmark: float  # E[max SR]
    dsr: float


@dataclass(frozen=True)
class DsrReport:
    sharpe: float
    n_obs: int
    skew: float
    kurtosis: float
    family: DsrAtCount
    global_: DsrAtCount

    @property
    def conservative_dsr(self) -> float:
        """What promotion (4D) uses: the lower of the family and global DSR."""
        return min(self.family.dsr, self.global_.dsr)


def _variance(srs: Sequence[float]) -> float:
    if len(srs) < 2:
        return 0.0
    m = math.fsum(srs) / len(srs)
    return math.fsum((s - m) ** 2 for s in srs) / (len(srs) - 1)


def deflated_sharpe(
    returns: Sequence[float],
    *,
    family_trials: int,
    family_sharpes: Sequence[float],
    global_trials: int,
    global_sharpes: Sequence[float],
) -> DsrReport:
    """DSR of ``returns`` at the family and the global trial count."""
    if family_trials > global_trials:
        raise ValueError("family trial count exceeds the global count")
    t = len(returns)
    sr, g3, g4 = sharpe(returns), skewness(returns), kurtosis(returns)
    if sr is None or g3 is None or g4 is None:
        raise ValueError("returns have no variance; DSR is undefined")
    floor = sharpe_variance_floor(t)

    def at(n: int, srs: Sequence[float]) -> DsrAtCount:
        v = max(_variance(srs), floor)
        bench = expected_max_sharpe(n, v)
        return DsrAtCount(n, v, bench, probabilistic_sharpe(sr, bench, t, g3, g4))

    return DsrReport(
        sharpe=sr, n_obs=t, skew=g3, kurtosis=g4,
        family=at(family_trials, family_sharpes),
        global_=at(global_trials, global_sharpes),
    )  # fmt: skip
