"""Seeded synthetic series with known volatility dynamics."""

from __future__ import annotations

import math
from datetime import date, timedelta

import numpy as np

from kestrel_models import DailySeries


def simulate(seed: int, dgp: str, n: int, symbol: str = "SIM") -> DailySeries:
    """``constant``, ``garch``, ``gjr``, or ``trend`` (past 20-day sum predicts sign)."""
    r = np.random.default_rng(seed)
    v = 1.0
    ret: list[float] = []
    rv: list[float] = []
    for _ in range(n):
        drift = 0.6 * math.copysign(1, math.fsum(ret[-20:])) if dgp == "trend" else 0.0
        x = float(drift + math.sqrt(v) * r.standard_normal())
        ret.append(x)
        rv.append(float(v * r.chisquare(78) / 78))
        if dgp == "garch":
            v = 0.03 + 0.10 * x * x + 0.87 * v
        elif dgp == "gjr":
            v = 0.03 + (0.03 + 0.14 * (x < 0)) * x * x + 0.87 * v
    d = date(2010, 1, 1)
    return DailySeries(symbol, tuple(d + timedelta(i) for i in range(n)), tuple(ret), tuple(rv))
