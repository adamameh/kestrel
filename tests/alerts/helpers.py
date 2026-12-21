"""Shared helpers for kestrel_alerts tests: fixture signals and the 2026 calendar."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path

from kestrel_alerts.builder import EntrySignal, ExitSignal
from kestrel_core.domain_types import Direction
from kestrel_core.market_calendar import MarketCalendar, SessionSpec, StaticCalendarSource

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
# Monday 2026-12-21 10:31 ET (EST, UTC-5): market open.
T_OPEN = datetime(2026, 12, 21, 15, 31, tzinfo=UTC)
T_SIGNAL = datetime(2026, 12, 21, 15, 30, tzinfo=UTC)  # close of the completed 10:29 bar


def calendar_2026() -> MarketCalendar:
    raw = json.loads((FIXTURES / "alpaca_calendar_2026.json").read_text())
    specs = [
        SessionSpec(
            date.fromisoformat(s["date"]),
            time.fromisoformat(s["open"]),
            time.fromisoformat(s["close"]),
        )
        for s in raw["sessions"]
    ]
    return MarketCalendar(StaticCalendarSource(date(2026, 1, 1), date(2026, 12, 31), specs))


def entry_signal(**over: object) -> EntrySignal:
    data: dict[str, object] = {
        "strategy_id": "fixture-orb",
        "symbol": "QQQ",
        "direction": Direction.LONG,
        "signal_ts": T_SIGNAL,
        "entry_trigger": "break above 10:00-10:30 range high",
        "entry_price": Decimal("520.00"),
        "stop_price": Decimal("517.50"),
        "target_price": Decimal("525.00"),
        "exit_rule": "target, stop, or 15:45 ET time exit",
        "invalidation": "close back inside the opening range",
        "regime": "trend_up",
    }
    data.update(over)
    return EntrySignal.model_validate(data)


def exit_signal(**over: object) -> ExitSignal:
    data: dict[str, object] = {
        "strategy_id": "fixture-orb",
        "symbol": "QQQ",
        "direction": Direction.LONG,
        "shares": 50,
        "reason": "target hit",
        "signal_price": Decimal("525.00"),
        "signal_ts": T_SIGNAL,
        "entry_fill_price": Decimal("520.05"),
    }
    data.update(over)
    return ExitSignal.model_validate(data)
