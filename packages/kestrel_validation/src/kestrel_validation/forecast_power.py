"""What the forward checkpoints can detect (Phase 5A.2). Arithmetic, no data.

    uv run python -m kestrel_validation.forecast_power

The smallest true improvement found with 80% probability at each planned checkpoint,
given its alpha and Holm's strictest share (alpha / registered trials). Direction: a
forecaster that says h or 1 - h and is right a share h of the time, against the coin
flip, so its Brier improvement is (h - 0.5)^2. Volatility: the day-to-day noise of the
QLIKE difference is taken from simulated GARCH data (GARCH against the rolling std).
"""

from __future__ import annotations

import math
import sys
from collections.abc import Sequence
from typing import Final

from scipy import optimize
from scipy import stats as sps

from kestrel_validation.forecast_ledger import load_alpha_plan
from kestrel_validation.forecast_stats import diebold_mariano, qlike

__all__ = ["effect_ratio", "hit_rate", "qlike_noise"]

POWER: Final = 0.8
SYMBOLS: Final = 4
TRIALS: Final = (6, 31)  # the four references only; every ladder model registered


def effect_ratio(days: int, alpha: float, power: float = POWER) -> float:
    """Mean daily improvement over its daily standard deviation needed for ``power``."""
    crit = float(sps.t.isf(alpha, days - 1))

    def gap(r: float) -> float:
        return float(sps.nct.sf(crit, days - 1, r * math.sqrt(days))) - power

    return float(optimize.brentq(gap, 1e-6, 5.0))


def hit_rate(days: int, alpha: float, independent: float) -> float:
    """Detectable hit rate if the symbols carry ``independent`` separate bets a day."""
    # One bet: improvement e^2 with sd 2e sqrt(h(1-h)), e = h - 0.5; so the ratio is
    # e / (2 sqrt(0.25 - e^2)), times sqrt(independent) for the daily mean.
    r = effect_ratio(days, alpha) / math.sqrt(independent)
    return 0.5 + r / math.sqrt(1 + 4 * r * r)


def qlike_noise(reps: int = 6) -> tuple[float, float]:
    """(baseline QLIKE, long-run daily sd of the pooled QLIKE difference), simulated."""
    from kestrel_validation.ladder_calibration import (  # noqa: PLC0415 - only the report needs it
        fast_walk,
        simulate_null,
    )

    base, sds = [], []
    for k in range(reps):
        series = simulate_null("garch_fat_tails", (77, k), 1500)
        a = list(zip(*(fast_walk("rolling_std", s, 1000, 50) for s in series), strict=True))
        b = list(zip(*(fast_walk("garch11", s, 1000, 50) for s in series), strict=True))
        y = [[s.rv[i] for s in series] for i in range(1000, 1500)]
        la = [math.fsum(map(qlike, f, r)) / len(r) for f, r in zip(a, y, strict=True)]
        lb = [math.fsum(map(qlike, f, r)) / len(r) for f, r in zip(b, y, strict=True)]
        t = diebold_mariano(la, lb)
        base.append(math.fsum(la) / len(la))
        sds.append(abs(t.mean / t.t) * math.sqrt(t.n))
    return math.fsum(base) / reps, math.fsum(sds) / reps


def main(argv: Sequence[str] | None = None) -> int:
    del argv
    base, sd = qlike_noise()
    out = [f"QLIKE noise: baseline {base:.3f}, daily sd of the difference {sd:.3f}", "",
           "| Trials | Days | Alpha per test | Hit rate, 4 independent symbols | "
           "Hit rate, all move together | Brier gain | QLIKE gain (share of baseline) |",
           "|---|---|---|---|---|---|---|"]  # fmt: skip
    for m in TRIALS:
        for c in load_alpha_plan().checkpoints:
            a = c.alpha / m
            lo, hi = hit_rate(c.days, a, SYMBOLS), hit_rate(c.days, a, 1)
            q = effect_ratio(c.days, a) * sd
            gain = f"{(lo - 0.5) ** 2:.4f} to {(hi - 0.5) ** 2:.4f}"
            out.append(f"| {m} | {c.days} | {a:.5f} | {lo:.1%} | {hi:.1%} | {gain} | "
                       f"{q:.3f} ({q / base:.0%}) |")  # fmt: skip
    sys.stdout.write("\n".join(out) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
