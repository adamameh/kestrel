"""DEMO DATA ONLY. Deterministic, generated numbers for the local UI prototype.

Nothing here comes from a broker, market data feed, or backtest. Every payload
carries ``demo: true`` and a label so the UI cannot present it as real.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from typing import Any

DEMO_LABEL = "DEMO DATA"
DEMO_SEED = 7
_START = datetime(2026, 1, 2, tzinfo=UTC)


def demo_equity_curve(days: int = 250, start_equity: float = 100_000.0) -> list[dict[str, Any]]:
    """Seeded random walk of daily closing equity (UTC dates)."""
    rng = random.Random(DEMO_SEED)  # noqa: S311 - demo numbers, not security
    equity = start_equity
    points: list[dict[str, Any]] = []
    for i in range(days):
        equity *= 1 + rng.gauss(0.0003, 0.008)
        points.append(
            {"t": (_START + timedelta(days=i)).date().isoformat(), "equity": round(equity, 2)}
        )
    return points


def demo_overview() -> dict[str, Any]:
    curve = demo_equity_curve()
    equity = curve[-1]["equity"]
    prev = curve[-2]["equity"]
    return {
        "demo": True,
        "label": DEMO_LABEL,
        "kpis": {
            "equity": equity,
            "todays_pnl": round(equity - prev, 2),
            "buying_power": round(equity * 2, 2),
            "open_positions": 0,
        },
        "equity_curve": curve,
        "positions": [],
        "orders": [],
    }
