"""Render alerts as plain text and as a Slack incoming-webhook payload.

Safety:
* Every dynamic string goes through ``clean``: control characters and newlines are
  flattened (no fake extra lines), ``@`` is neutralised, and Slack's three control
  characters ``& < >`` are escaped, so text cannot form links or mentions.
* Anything not computed renders as ``n/a``, never 0 or a placeholder.
* Times are stored UTC and shown here in US/Eastern with the zone abbreviation.
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal
from typing import Any, Final
from zoneinfo import ZoneInfo

from kestrel_alerts.schema import (
    AlertAction,
    CatalystFlags,
    CatalystStatus,
    FillState,
    TradeAlert,
)

__all__ = ["NA", "clean", "et", "money", "render_text", "slack_payload"]

NA: Final = "n/a"
ET: Final = ZoneInfo("America/New_York")
_CTRL: Final = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+")
_MAX: Final = 300


def clean(value: object) -> str:
    """Make one value safe for a single line of Slack text."""
    s = _CTRL.sub(" ", str(value)).strip()[:_MAX]
    s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return s.replace("@", "(at)")


def et(t: datetime) -> str:
    return t.astimezone(ET).strftime("%Y-%m-%d %H:%M:%S %Z")


def money(v: Decimal | None) -> str:
    return NA if v is None else f"${v:,.2f}"


def _num(v: Decimal | None, suffix: str = "") -> str:
    return NA if v is None else f"{v:,.2f}{suffix}"


def _catalyst(c: CatalystFlags | None) -> str:
    if c is None:
        return NA
    if c.status is CatalystStatus.UNAVAILABLE:
        return f"{NA} ({clean(c.reason)})"
    if c.earnings_within_48h:
        return (
            f"EARNINGS within 48h ({et(c.earnings_at)})" if c.earnings_at else "EARNINGS within 48h"
        )
    return "no earnings within 48h"


def _fill(a: TradeAlert) -> str:
    f = a.fill
    if f.state is FillState.BLOCKED:
        rule = f.blocked_rule.value if f.blocked_rule else NA
        return f"BLOCKED by {rule}: {clean(f.blocked_detail or NA)}"
    if f.state is FillState.PAPER_FILLED:
        return (
            f"PAPER_FILLED at {money(f.fill_price)} (signal {money(f.signal_price)}, "
            f"slippage {_num(f.slippage_bps, ' bps')})"
        )
    if f.state is FillState.PAPER_SUBMITTED:
        return "PAPER_SUBMITTED"
    if f.state is FillState.PAPER_PENDING:
        return "PAPER_PENDING (eligible for a paper order; not submitted yet)"
    return "NOT_SUBMITTED (alert only, no order)"


def render_text(a: TradeAlert) -> list[str]:
    """Lines of the alert, already cleaned. Shared by Slack and the dry run."""
    lines = [
        f"{a.action.value} {a.symbol} | {clean(a.strategy_id)} | {a.exec_mode.value} | {et(a.ts)}",
    ]
    if a.plan is not None:
        p = a.plan
        s = p.sizing
        lines += [
            f"Entry: {clean(p.entry_trigger)} @ {money(p.entry_price)} ({p.direction.value})",
            f"Stop: {money(p.stop_price)} | Target: {money(p.target_price)} | "
            f"R:R {_num(p.reward_risk)}",
            f"Exit rule: {clean(p.exit_rule)}",
            (
                f"Size: {s.shares} sh | {money(s.notional)} | {_num(s.pct_equity, '%')} of equity"
                f" | risk {money(s.risk_amount)} | cap: {clean(s.binding)}"
                + (" (shrunk by risk book)" if s.shrunk_by_risk_book else "")
                if s is not None
                else f"Size: {NA}"
            ),
        ]
    if a.exit is not None:
        x = a.exit
        lines += [
            f"Exit: {x.shares} sh {x.direction.value} @ {money(x.signal_price)} | "
            f"entry fill {money(x.entry_fill_price)}",
            f"Reason: {clean(x.reason)}",
        ]
    if a.action is not AlertAction.EXIT:
        lines.append(f"Invalidation: {clean(a.invalidation or NA)}")
    lines += [
        f"Regime: {clean(a.regime or NA)} | Catalyst: {_catalyst(a.catalyst)}",
        f"Status: {_fill(a)}",
    ]
    lines += [f"Note: {clean(n)}" for n in a.notes]
    return lines


def slack_payload(a: TradeAlert) -> dict[str, Any]:
    lines = render_text(a)
    return {"text": "\n".join([f"*{lines[0]}*", *lines[1:]])}
