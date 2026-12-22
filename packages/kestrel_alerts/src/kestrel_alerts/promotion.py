"""Read-only promotion eligibility view (CLAUDE.md promotion gates).

This module REPORTS; it does not promote. It reads the governance-owned gate result
(``harness_passed``, covering DSR, PBO, cost stress and the other Phase 4 gates) and
the forward paper scorecard, and checks:

1. Phase 4 harness passed
2. paper shadow period >= ``min_shadow_days`` (60-90, owner sets)
3. trades >= ``min_trades``
4. net-of-cost expectancy > 0
5. max drawdown % <= ``max_drawdown_pct``
6. the scorecard holds only trades from the shadow period (first trade >= start)

``as_of`` must be the exchange date (``MarketCalendar.exchange_date(clock.now())``).

Thresholds have NO defaults (owner, 2026-12-21). Any unset threshold, missing
evidence or undefined metric fails its check, so the result is "not eligible" until
every check passes. Agents cannot change thresholds through this module.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from kestrel_alerts.schema import StrategyId
from kestrel_alerts.scorecard import Scorecard

__all__ = ["CheckResult", "Eligibility", "GateEvidence", "PromotionThresholds", "evaluate"]


class PromotionThresholds(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    min_shadow_days: int | None = Field(default=None, ge=60, le=90)
    min_trades: int | None = Field(default=None, ge=1)
    max_drawdown_pct: Decimal | None = Field(default=None, gt=0, le=100)


class GateEvidence(BaseModel):
    """Written by governance (harness, shadow start); read-only here. Phase 4D:
    ``kestrel_validation.gates.gate_status`` gives ``harness_passed`` and
    ``shadow_start`` (the exchange date of the gate pass)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    strategy_id: StrategyId
    harness_passed: bool
    shadow_start: date | None = None


class CheckResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    passed: bool
    detail: str


class Eligibility(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    strategy_id: StrategyId
    eligible: bool
    checks: tuple[CheckResult, ...]

    @property
    def failing(self) -> tuple[CheckResult, ...]:
        return tuple(c for c in self.checks if not c.passed)


def evaluate(  # noqa: PLR0912 - one branch per gate check, kept flat for review
    card: Scorecard,
    evidence: GateEvidence | None,
    thresholds: PromotionThresholds,
    *,
    as_of: date,
) -> Eligibility:
    if evidence is not None and evidence.strategy_id != card.strategy_id:
        raise ValueError("gate evidence is for another strategy")
    checks: list[CheckResult] = []

    def add(name: str, passed: bool, detail: str) -> None:
        checks.append(CheckResult(name=name, passed=passed, detail=detail))

    if evidence is None:
        add("harness", False, "no gate record")
    else:
        add(
            "harness",
            evidence.harness_passed,
            "passed" if evidence.harness_passed else "not passed",
        )

    if thresholds.min_shadow_days is None:
        add("shadow_days", False, "threshold not set")
    elif evidence is None or evidence.shadow_start is None:
        add("shadow_days", False, "shadow period not started")
    else:
        days = (as_of - evidence.shadow_start).days
        add(
            "shadow_days",
            days >= thresholds.min_shadow_days,
            f"{days} of {thresholds.min_shadow_days} days",
        )

    # Only forward paper trades from the shadow period count toward the gates.
    if evidence is None or evidence.shadow_start is None:
        add("shadow_trades_only", False, "shadow period not started")
    elif card.first_trade is not None and card.first_trade.date() < evidence.shadow_start:
        add("shadow_trades_only", False, "scorecard includes trades before shadow start")
    else:
        add("shadow_trades_only", True, "all trades inside shadow period")

    if thresholds.min_trades is None:
        add("min_trades", False, "threshold not set")
    else:
        add(
            "min_trades",
            card.trades >= thresholds.min_trades,
            f"{card.trades} of {thresholds.min_trades}",
        )

    if card.expectancy is None:
        add("expectancy", False, "n/a (no trades)")
    else:
        add("expectancy", card.expectancy > 0, f"${card.expectancy} per trade net")

    if thresholds.max_drawdown_pct is None:
        add("max_drawdown", False, "threshold not set")
    elif card.max_drawdown_pct is None:
        add("max_drawdown", False, "n/a (no trades or no starting equity)")
    else:
        add(
            "max_drawdown",
            card.max_drawdown_pct <= thresholds.max_drawdown_pct,
            f"{card.max_drawdown_pct}% vs limit {thresholds.max_drawdown_pct}%",
        )

    return Eligibility(
        strategy_id=card.strategy_id,
        eligible=all(c.passed for c in checks),
        checks=tuple(checks),
    )
