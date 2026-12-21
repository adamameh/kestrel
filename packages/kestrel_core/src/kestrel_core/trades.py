"""Closed round-trip trade records shared by the backtester, the scorecard and (Phase 8)
the executor's ledger.

Moved here from ``kestrel_alerts`` (owner, Phase 4A) so the backtester can emit the
scorecard's input format without depending on the alerts package. ``kestrel_alerts``
re-exports every name, so existing imports keep working.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Final, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from kestrel_core.domain_types import ID_PATTERN, Direction, Symbol, UtcDatetime

__all__ = ["BPS", "OrderSide", "PaperTrade", "StrategyId", "slippage_bps"]

BPS: Final = Decimal(10_000)

StrategyId = Annotated[str, StringConstraints(pattern=ID_PATTERN)]


class OrderSide(StrEnum):
    BUY = "buy"
    SELL = "sell"


def slippage_bps(side: OrderSide, signal_price: Decimal, fill_price: Decimal) -> Decimal:
    """Slippage in basis points; positive = adverse (paid more / received less)."""
    if signal_price <= 0 or fill_price <= 0:
        raise ValueError("prices must be > 0")
    diff = fill_price - signal_price if side is OrderSide.BUY else signal_price - fill_price
    return (diff / signal_price * BPS).quantize(Decimal("0.01"))


class PaperTrade(BaseModel):
    """One closed round trip (paper ledger, Phase 8; or a backtest trade, Phase 4A).

    ``dividend_cash`` is signed cash from dividends while the position was held
    (long receives, short pays). Intraday trades never hold over an ex-date, so it
    is 0 for them; it is in the record so the format does not change later.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    trade_id: str = Field(min_length=1, max_length=128)
    strategy_id: StrategyId
    symbol: Symbol
    direction: Direction
    qty: int = Field(gt=0)
    signal_entry_price: Decimal = Field(gt=0)
    entry_fill_price: Decimal = Field(gt=0)
    entry_ts: UtcDatetime
    signal_exit_price: Decimal | None = Field(default=None, gt=0)
    exit_fill_price: Decimal = Field(gt=0)
    exit_ts: UtcDatetime
    fees: Decimal = Field(default=Decimal(0), ge=0)
    dividend_cash: Decimal = Decimal(0)
    exit_reason: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,31}$")] | None = None

    @model_validator(mode="after")
    def _order(self) -> Self:
        if self.exit_ts < self.entry_ts:
            raise ValueError("exit_ts before entry_ts")
        return self

    @property
    def net_pnl(self) -> Decimal:
        sign = 1 if self.direction is Direction.LONG else -1
        gross = sign * (self.exit_fill_price - self.entry_fill_price) * self.qty
        return gross - self.fees + self.dividend_cash

    @property
    def entry_slippage_bps(self) -> Decimal:
        side = OrderSide.BUY if self.direction is Direction.LONG else OrderSide.SELL
        return slippage_bps(side, self.signal_entry_price, self.entry_fill_price)

    @property
    def exit_slippage_bps(self) -> Decimal | None:
        if self.signal_exit_price is None:
            return None
        side = OrderSide.SELL if self.direction is Direction.LONG else OrderSide.BUY
        return slippage_bps(side, self.signal_exit_price, self.exit_fill_price)
