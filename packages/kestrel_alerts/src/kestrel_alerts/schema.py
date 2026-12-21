"""Typed trade alerts: BUY / SELL / EXIT / BLOCKED.

An alert is a frozen, validated record of a decision the deterministic system made
(or refused to make). It is display data only: nothing reads an alert to place an
order. Money and prices are ``Decimal``; timestamps are UTC (ET is rendered only at
format time).

Field meanings:

* BUY / SELL: a long / short entry the strategy signalled.
* EXIT: a position close (stop, target, time or rule exit).
* BLOCKED: an entry the strategy signalled that a rule refused; ``fill.blocked_rule``
  names the exact rule.

``exec_mode`` is the per-strategy execution mode, distinct from ``KESTREL_MODE``
(which is always ``paper`` before Phase 11). ALERT_ONLY means no order exists.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Final, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from kestrel_core.domain_types import ID_PATTERN, Direction, Symbol, UtcDatetime

__all__ = [
    "BPS",
    "AlertAction",
    "BlockedRule",
    "CatalystFlags",
    "CatalystStatus",
    "ExecMode",
    "ExitInfo",
    "FillState",
    "FillStatus",
    "OrderSide",
    "SizingInfo",
    "TradeAlert",
    "TradePlan",
    "slippage_bps",
]

BPS: Final = Decimal(10_000)

# Free text that may later carry third-party content is bounded and single-line-ish.
ShortText = Annotated[str, StringConstraints(min_length=1, max_length=280, strip_whitespace=True)]
StrategyId = Annotated[str, StringConstraints(pattern=ID_PATTERN)]
Tag = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]

_FROZEN = ConfigDict(frozen=True, extra="forbid")


class AlertAction(StrEnum):
    BUY = "BUY"
    SELL = "SELL"
    EXIT = "EXIT"
    BLOCKED = "BLOCKED"


class ExecMode(StrEnum):
    PAPER_AUTO = "PAPER_AUTO"
    ALERT_ONLY = "ALERT_ONLY"


class FillState(StrEnum):
    NOT_SUBMITTED = "NOT_SUBMITTED"  # ALERT_ONLY: no order exists
    PAPER_PENDING = "PAPER_PENDING"  # PAPER_AUTO granted; no executor ack yet (no order yet)
    PAPER_SUBMITTED = "PAPER_SUBMITTED"
    PAPER_FILLED = "PAPER_FILLED"
    BLOCKED = "BLOCKED"


class OrderSide(StrEnum):
    BUY = "buy"
    SELL = "sell"


class BlockedRule(StrEnum):
    """Every rule that can block an entry. Values are stable ids for audit and alerts."""

    KILL_SWITCH = "kill_switch"
    SIZING_INVALID = "sizing_invalid"
    SIZING_ZERO = "sizing_zero"
    RISK_BUCKET_CAP = "risk_bucket_cap"
    RISK_PORTFOLIO_CAP = "risk_portfolio_cap"
    RISK_UNMAPPED_SYMBOL = "risk_unmapped_symbol"
    RISK_INVALID_INPUT = "risk_invalid_input"
    MARKET_CLOSED = "market_closed"
    STALE_SIGNAL = "stale_signal"


def slippage_bps(side: OrderSide, signal_price: Decimal, fill_price: Decimal) -> Decimal:
    """Slippage in basis points; positive = adverse (paid more / received less)."""
    if signal_price <= 0 or fill_price <= 0:
        raise ValueError("prices must be > 0")
    diff = fill_price - signal_price if side is OrderSide.BUY else signal_price - fill_price
    return (diff / signal_price * BPS).quantize(Decimal("0.01"))


class SizingInfo(BaseModel):
    """Size from kestrel_core.sizing, after the RiskBook check."""

    model_config = _FROZEN

    shares: int = Field(ge=0)
    notional: Decimal = Field(ge=0)
    pct_equity: Decimal = Field(ge=0)  # notional / equity * 100
    risk_amount: Decimal = Field(ge=0)  # shares * |entry - stop|
    binding: str = Field(min_length=1, max_length=64)  # which cap set the size
    shrunk_by_risk_book: bool = False


class TradePlan(BaseModel):
    model_config = _FROZEN

    direction: Direction
    entry_trigger: ShortText
    entry_price: Decimal = Field(gt=0)
    stop_price: Decimal = Field(gt=0)
    target_price: Decimal | None = Field(default=None, gt=0)
    exit_rule: ShortText
    sizing: SizingInfo | None = None

    @model_validator(mode="after")
    def _sides(self) -> Self:
        long = self.direction is Direction.LONG
        if long and not self.stop_price < self.entry_price:
            raise ValueError("long stop must be below entry")
        if not long and not self.stop_price > self.entry_price:
            raise ValueError("short stop must be above entry")
        if self.target_price is not None:
            if long and not self.target_price > self.entry_price:
                raise ValueError("long target must be above entry")
            if not long and not self.target_price < self.entry_price:
                raise ValueError("short target must be below entry")
        return self

    @property
    def reward_risk(self) -> Decimal | None:
        """|target - entry| / |entry - stop|; None (shown as n/a) without a target."""
        if self.target_price is None:
            return None
        risk = abs(self.entry_price - self.stop_price)
        return (abs(self.target_price - self.entry_price) / risk).quantize(Decimal("0.01"))


class ExitInfo(BaseModel):
    model_config = _FROZEN

    direction: Direction  # of the position being closed
    shares: int = Field(gt=0)
    reason: ShortText
    signal_price: Decimal = Field(gt=0)
    entry_fill_price: Decimal | None = Field(default=None, gt=0)


class FillStatus(BaseModel):
    model_config = _FROZEN

    state: FillState
    side: OrderSide | None = None
    signal_price: Decimal | None = Field(default=None, gt=0)
    fill_price: Decimal | None = Field(default=None, gt=0)
    blocked_rule: BlockedRule | None = None
    blocked_detail: ShortText | None = None

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.state is FillState.PAPER_FILLED:
            if self.side is None or self.signal_price is None or self.fill_price is None:
                raise ValueError("PAPER_FILLED needs side, signal_price and fill_price")
        elif self.fill_price is not None:
            raise ValueError("fill_price only allowed when PAPER_FILLED")
        if (self.state is FillState.BLOCKED) != (self.blocked_rule is not None):
            raise ValueError("blocked_rule is required for BLOCKED and forbidden otherwise")
        return self

    @property
    def slippage_bps(self) -> Decimal | None:
        if self.state is not FillState.PAPER_FILLED:
            return None
        if self.side is None or self.signal_price is None or self.fill_price is None:
            return None  # unreachable: the validator requires all three
        return slippage_bps(self.side, self.signal_price, self.fill_price)


class CatalystStatus(StrEnum):
    OK = "ok"
    UNAVAILABLE = "unavailable"  # timeout, error, budget cap, or no provider


class CatalystFlags(BaseModel):
    """Optional context. UNAVAILABLE never stops an alert."""

    model_config = _FROZEN

    status: CatalystStatus
    earnings_within_48h: bool | None = None
    earnings_at: UtcDatetime | None = None
    reason: str | None = Field(default=None, max_length=64)  # why unavailable

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.status is CatalystStatus.OK and self.earnings_within_48h is None:
            raise ValueError("OK catalyst flags need earnings_within_48h")
        if self.status is CatalystStatus.UNAVAILABLE and (
            self.earnings_within_48h is not None or self.reason is None
        ):
            raise ValueError("UNAVAILABLE carries a reason and no flags")
        return self


class TradeAlert(BaseModel):
    model_config = _FROZEN

    alert_id: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9_.:-]{7,127}$")]
    action: AlertAction
    symbol: Symbol
    strategy_id: StrategyId
    exec_mode: ExecMode
    ts: UtcDatetime
    plan: TradePlan | None = None
    exit: ExitInfo | None = None
    invalidation: ShortText | None = None
    regime: Tag | None = None
    fill: FillStatus
    catalyst: CatalystFlags | None = None
    notes: tuple[ShortText, ...] = ()

    @model_validator(mode="after")
    def _shape(self) -> Self:
        a = self.action
        if a is AlertAction.EXIT:
            if self.exit is None or self.plan is not None:
                raise ValueError("EXIT carries exit info and no entry plan")
        elif self.plan is None or self.exit is not None:
            raise ValueError(f"{a} carries an entry plan and no exit info")
        if a in (AlertAction.BUY, AlertAction.SELL):
            assert self.plan is not None  # noqa: S101 - checked above
            want = Direction.LONG if a is AlertAction.BUY else Direction.SHORT
            if self.plan.direction is not want:
                raise ValueError(f"{a} needs direction {want}")
            if self.plan.sizing is None or self.plan.sizing.shares < 1:
                raise ValueError(f"{a} needs sizing with at least 1 share")
        if (a is AlertAction.BLOCKED) != (self.fill.state is FillState.BLOCKED):
            raise ValueError("BLOCKED action and BLOCKED fill state go together")
        if self.exec_mode is ExecMode.ALERT_ONLY and self.fill.state in (
            FillState.PAPER_PENDING,
            FillState.PAPER_SUBMITTED,
            FillState.PAPER_FILLED,
        ):
            raise ValueError("ALERT_ONLY alerts cannot carry a paper order state")
        return self
