"""Synthetic data with a KNOWN answer for the Phase 4B harness tests.

* ``noise_matrix``   M variants of i.i.d. Gaussian session returns, mean 0: nothing
                     may pass.
* ``planted_matrix`` the same plus one variant with a true positive mean: it must be
                     detected.
* ``edge_bars``      1m bars through the real engine: a random walk, optionally with
                     a planted upward drift between minutes DRIFT_FROM and DRIFT_TO
                     of every session (an edge a spec can express).
"""

from __future__ import annotations

import math
import random
from datetime import date, time, timedelta
from decimal import Decimal
from typing import Any

from tests.backtester.helpers import HYP, bar, et

from kestrel_core.bars import Bar
from kestrel_core.strategy_spec import StrategySpec

SESSION_MINUTES = 60
CLOSE = time(10, 30)  # 09:30-10:30 sessions keep the engine runs fast
DRIFT_FROM, DRIFT_TO = 20, 30
FAMILY = "synthetic-open-drift"


def noise_matrix(seed: int, *, m: int, t: int, sd: float = 0.01) -> dict[str, list[float]]:
    rng = random.Random(seed)
    return {f"v{i:02d}": [rng.gauss(0.0, sd) for _ in range(t)] for i in range(m)}


def planted_matrix(
    seed: int, *, m: int, t: int, sr: float, sd: float = 0.01
) -> dict[str, list[float]]:
    """Noise, except variant 'v00' has true per-session Sharpe ``sr``."""
    out = noise_matrix(seed, m=m, t=t, sd=sd)
    out["v00"] = [x + sr * sd for x in out["v00"]]
    return out


def weekdays(start: date, n: int) -> list[date]:
    out, d = list[date](), start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def edge_bars(  # noqa: PLR0913 - test builder with defaults
    seed: int,
    days: list[date],
    *,
    drift_per_min: float,
    sd_per_min: float = 0.0005,
    drift_from: int = DRIFT_FROM,
    drift_to: int = DRIFT_TO,
) -> dict[str, list[Bar]]:
    """QQQ 1m bars; each bar opens at the prior close (sessions chain). The drift
    applies to bars ``drift_from <= i < drift_to`` (minutes after the open)."""
    rng = random.Random(seed)
    px, out = 100.0, list[Bar]()
    for d in days:
        start = et(d, 9, 30)
        for i in range(SESSION_MINUTES):
            drift = drift_per_min if drift_from <= i < drift_to else 0.0
            nxt = px * math.exp(drift + rng.gauss(0.0, sd_per_min))
            o, c = Decimal(f"{px:.2f}"), Decimal(f"{nxt:.2f}")
            out.append(bar(start + timedelta(minutes=i), o, max(o, c), min(o, c), c))
            px = nxt
    return {"QQQ": out}


def window_spec(entry_min: int, exit_min: int, **over: Any) -> StrategySpec:
    """Long from ``entry_min`` to ``exit_min`` minutes after the open (one variant)."""
    data: dict[str, Any] = {
        "strategy_id": f"drift-{entry_min}-{exit_min}",
        "family_id": FAMILY,
        "hypothesis": HYP,
        "universe": ["QQQ"],
        "bar_minutes": 1,
        "direction": "long",
        "entry": {"all_of": [{"left": {"kind": "minutes_since_open"}, "op": "ge",
                              "right": {"kind": "const", "value": entry_min}}]},
        "exit": {"all_of": [{"left": {"kind": "minutes_since_open"}, "op": "ge",
                             "right": {"kind": "const", "value": exit_min}}]},
        "stop": {"kind": "percent", "pct": "3"},
        "risk_fraction": "0.01",
    }  # fmt: skip
    data.update(over)
    return StrategySpec.model_validate(data)
