"""End-of-day Slack digest: scorecard + promotion status per strategy.

Scheduler fires often; ``digest_due`` decides from Alpaca's calendar (never a
hardcoded time) whether today's session has closed and the digest is not yet sent.
Early closes and holidays come from the calendar. Any calendar error means "not due"
(the digest is retried on the next tick).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from decimal import Decimal

from kestrel_alerts.dispatch import Deliverable
from kestrel_alerts.formatting import NA, clean, et, money
from kestrel_alerts.promotion import Eligibility
from kestrel_alerts.scorecard import Scorecard
from kestrel_core.domain_types import ensure_utc
from kestrel_core.market_calendar import MarketCalendar

__all__ = ["digest_deliverable", "digest_due", "render_digest"]


def digest_due(calendar: MarketCalendar, now: datetime, last_sent: date | None) -> date | None:
    """The session date to report, or None if not due yet / already sent / unknown."""
    try:
        now = ensure_utc(now)
        day = MarketCalendar.exchange_date(now)
        session = calendar.session_on(day)
    except Exception:  # noqa: BLE001 - ambiguity: not due, try again next tick
        return None
    if session is None or now < session.close_utc or last_sent == day:
        return None
    return day


def _pct(v: Decimal | None) -> str:
    return NA if v is None else f"{v * 100:.1f}%"


def _n(v: Decimal | None, suffix: str = "") -> str:
    return NA if v is None else f"{v}{suffix}"


def render_digest(
    day: date, rows: Sequence[tuple[Scorecard, Eligibility]], now: datetime
) -> list[str]:
    lines = [f"Kestrel paper digest for {day.isoformat()} (generated {et(now)})"]
    if not rows:
        lines.append("No strategies in forward test.")
    for card, elig in rows:
        if card.strategy_id != elig.strategy_id:
            raise ValueError("scorecard and eligibility rows do not match")
        status = "ELIGIBLE for review" if elig.eligible else "not eligible"
        failing = ", ".join(f"{c.name} ({clean(c.detail)})" for c in elig.failing)
        lines += [
            f"{clean(card.strategy_id)}: {card.trades} trades | win {_pct(card.win_rate)} | "
            f"PF {_n(card.profit_factor)} | exp {money(card.expectancy)} | "
            f"net {money(card.net_pnl)}",
            f"  max DD {money(card.max_drawdown)} ({_n(card.max_drawdown_pct, '%')}) | "
            f"slippage entry {_n(card.avg_entry_slippage_bps, ' bps')}, "
            f"exit {_n(card.avg_exit_slippage_bps, ' bps')}",
            f"  promotion: {status}" + (f"; failing: {failing}" if failing else ""),
        ]
    return lines


def digest_deliverable(
    day: date, rows: Sequence[tuple[Scorecard, Eligibility]], now: datetime
) -> Deliverable:
    lines = render_digest(day, rows, now)
    return Deliverable(
        kind="eod_digest",
        key=f"digest:{day.isoformat()}",
        payload={"text": "\n".join([f"*{lines[0]}*", *lines[1:]])},
        meta={"day": day.isoformat(), "strategies": str(len(rows))},
    )
