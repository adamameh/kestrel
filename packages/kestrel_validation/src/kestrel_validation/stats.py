"""Moments and Sharpe ratios of per-session return series (float analytics only;
money math stays Decimal in the backtester)."""

from __future__ import annotations

import math
from collections.abc import Sequence

__all__ = ["kurtosis", "mean", "sharpe", "sharpe_or_zero", "skewness", "stdev"]


def mean(xs: Sequence[float]) -> float:
    if not xs:
        raise ValueError("empty series")
    return math.fsum(xs) / len(xs)


def stdev(xs: Sequence[float]) -> float:
    """Sample standard deviation (n - 1)."""
    if len(xs) < 2:
        raise ValueError("need at least 2 observations")
    m = mean(xs)
    return math.sqrt(math.fsum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def sharpe(xs: Sequence[float]) -> float | None:
    """Per-period Sharpe (mean / sample stdev, no annualization, zero risk-free).
    None when the series has no variance (e.g. no trades)."""
    sd = stdev(xs)
    return None if sd == 0 else mean(xs) / sd


def sharpe_or_zero(xs: Sequence[float]) -> float:
    """Sharpe for ranking: 0 for a flat series, +/-inf for a constant nonzero one."""
    sd = stdev(xs)
    if sd == 0:
        m = mean(xs)
        return 0.0 if m == 0 else math.copysign(math.inf, m)
    return mean(xs) / sd


def _central(xs: Sequence[float], k: int) -> float:
    m = mean(xs)
    return math.fsum((x - m) ** k for x in xs) / len(xs)


def skewness(xs: Sequence[float]) -> float | None:
    """Population skewness E[(x-mu)^3] / sigma^3 (as in Bailey & Lopez de Prado)."""
    m2 = _central(xs, 2)
    return None if m2 == 0 else _central(xs, 3) / m2**1.5


def kurtosis(xs: Sequence[float]) -> float | None:
    """Population kurtosis E[(x-mu)^4] / sigma^4, NOT excess (normal = 3)."""
    m2 = _central(xs, 2)
    return None if m2 == 0 else _central(xs, 4) / m2**2
