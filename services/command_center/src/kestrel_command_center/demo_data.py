"""Pre-launch display data for the local UI prototype.

Nothing has run yet: no broker connection, no market data, no agents. Values
here are either stated assumptions (labelled as such) or empty. Anything not
computed is ``None`` and rendered as "n/a". Every payload carries ``demo: true``.
"""

from __future__ import annotations

import random
import zlib
from datetime import UTC, datetime, timedelta
from typing import Any

DEMO_LABEL = "DEMO DATA"
ASSUMED_NOTE = "assumed paper starting balance, not connected"
ASSUMED_STARTING_EQUITY = 100_000.0


def demo_overview() -> dict[str, Any]:
    return {
        "demo": True,
        "label": DEMO_LABEL,
        "state": "pre-launch",
        "kpis": {
            "equity": {"value": ASSUMED_STARTING_EQUITY, "note": ASSUMED_NOTE},
            "todays_pnl": {"value": 0.0, "note": "nothing has run yet"},
            "buying_power": {"value": ASSUMED_STARTING_EQUITY * 2, "note": ASSUMED_NOTE},
            "open_positions": {"value": 0, "note": None},
        },
        "equity_curve": [],
        "positions": [],
        "orders": [],
    }


# ---- Stocks tab: SAMPLE candles. Not market data. No pipeline exists until Phase 3.
SAMPLE_BANNER = "SAMPLE CANDLES, NOT MARKET DATA"
SAMPLE_SYMBOLS = ("QQQ", "SPY", "IWM", "NVDA")
SAMPLE_TIMEFRAMES = {"5m": 300, "15m": 900, "1h": 3600, "1D": 86400}
_SAMPLE_START = datetime(2026, 1, 2, tzinfo=UTC)


def sample_candles(symbol: str, timeframe: str, count: int = 120) -> dict[str, Any]:
    """Seeded random candles. Every symbol starts at 100.00 so none resembles a real price."""
    if symbol not in SAMPLE_SYMBOLS:
        raise ValueError("unknown sample symbol")
    if timeframe not in SAMPLE_TIMEFRAMES:
        raise ValueError("unknown sample timeframe")
    rng = random.Random(zlib.crc32(f"{symbol}:{timeframe}".encode()))  # noqa: S311 - not security
    step = timedelta(seconds=SAMPLE_TIMEFRAMES[timeframe])
    vol = 0.002 * (SAMPLE_TIMEFRAMES[timeframe] / 300) ** 0.5
    close = 100.0
    candles: list[dict[str, Any]] = []
    for i in range(count):
        open_ = close
        close = max(0.01, open_ * (1 + rng.gauss(0, vol)))
        high = max(open_, close) * (1 + abs(rng.gauss(0, vol / 2)))
        low = min(open_, close) * (1 - abs(rng.gauss(0, vol / 2)))
        candles.append(
            {
                "t": (_SAMPLE_START + step * i).isoformat().replace("+00:00", "Z"),
                "o": round(open_, 2),
                "h": round(high, 2),
                "l": round(low, 2),
                "c": round(close, 2),
            }
        )
    return {
        "demo": True,
        "sample": True,
        "label": DEMO_LABEL,
        "banner": SAMPLE_BANNER,
        "symbol": symbol,
        "timeframe": timeframe,
        "candles": candles,
    }


# ---- Agents tab: nothing is built yet. Phases from CLAUDE.md.
TEAMS = (
    ("Research", 5),
    ("Web/Dashboard", 6),
    ("Trading", 8),
    ("Opportunities", 10),
)


def demo_agents() -> dict[str, Any]:
    return {
        "demo": True,
        "label": DEMO_LABEL,
        "kill_switch": {"global": None, "note": "n/a (built in Phase 1)"},
        "teams": [
            {
                "name": name,
                "status": "Not built yet",
                "phase": phase,
                "budget_used": None,
                "last_action": "none",
            }
            for name, phase in TEAMS
        ],
    }
