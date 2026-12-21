"""Forward-test (paper) scorecard per strategy, from closed paper trades.

All figures are net of fees and use actual fill prices, so slippage is already in
P&L. Slippage is also reported separately (signal price vs fill, bps, positive =
adverse). Anything that is undefined (no trades, no losing trades, no starting
equity) is ``None`` and renders as ``n/a``: never 0, never infinity.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import Final, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from kestrel_alerts.schema import OrderSide, StrategyId, slippage_bps
from kestrel_core.domain_types import Direction, Symbol, UtcDatetime

__all__ = ["PaperTrade", "Scorecard", "compute_scorecard"]

_CENT: Final = Decimal("0.01")
_RATIO: Final = Decimal("0.0001")


class PaperTrade(BaseModel):
    """One closed paper round trip, as the executor's ledger will record it (Phase 8)."""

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

    @model_validator(mode="after")
    def _order(self) -> Self:
        if self.exit_ts < self.entry_ts:
            raise ValueError("exit_ts before entry_ts")
        return self

    @property
    def net_pnl(self) -> Decimal:
        sign = 1 if self.direction is Direction.LONG else -1
        return sign * (self.exit_fill_price - self.entry_fill_price) * self.qty - self.fees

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


class Scorecard(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    strategy_id: StrategyId
    trades: int
    wins: int
    losses: int
    win_rate: Decimal | None  # fraction 0..1
    profit_factor: Decimal | None  # gross win / gross loss; None without losses
    expectancy: Decimal | None  # mean net P&L per trade, $
    net_pnl: Decimal
    max_drawdown: Decimal | None  # $ from peak of closed-trade equity
    max_drawdown_pct: Decimal | None  # % of peak equity; needs starting equity
    avg_entry_slippage_bps: Decimal | None
    avg_exit_slippage_bps: Decimal | None
    first_trade: UtcDatetime | None
    last_trade: UtcDatetime | None


def _mean(xs: Sequence[Decimal]) -> Decimal | None:
    return (sum(xs, Decimal(0)) / len(xs)).quantize(_CENT) if xs else None


def compute_scorecard(
    strategy_id: str,
    trades: Sequence[PaperTrade],
    *,
    starting_equity: Decimal | None = None,
) -> Scorecard:
    if any(t.strategy_id != strategy_id for t in trades):
        raise ValueError("trade from another strategy in this scorecard")
    if starting_equity is not None and starting_equity <= 0:
        raise ValueError("starting_equity must be > 0")
    ts = sorted(trades, key=lambda t: (t.exit_ts, t.trade_id))
    if len({t.trade_id for t in ts}) != len(ts):
        raise ValueError("duplicate trade_id")
    pnls = [t.net_pnl for t in ts]
    n = len(ts)
    wins = sum(1 for p in pnls if p > 0)
    losses = sum(1 for p in pnls if p < 0)
    gross_win = sum((p for p in pnls if p > 0), Decimal(0))
    gross_loss = -sum((p for p in pnls if p < 0), Decimal(0))

    max_dd: Decimal | None = None
    max_dd_pct: Decimal | None = None
    if n:
        base = starting_equity if starting_equity is not None else Decimal(0)
        equity = peak = base
        dd = dd_pct = Decimal(0)
        for p in pnls:
            equity += p
            peak = max(peak, equity)
            dd = max(dd, peak - equity)
            if starting_equity is not None and peak > 0:
                dd_pct = max(dd_pct, (peak - equity) / peak * 100)
        max_dd = dd.quantize(_CENT)
        max_dd_pct = dd_pct.quantize(_CENT) if starting_equity is not None else None

    exit_slips = [s for s in (t.exit_slippage_bps for t in ts) if s is not None]
    return Scorecard(
        strategy_id=strategy_id,
        trades=n,
        wins=wins,
        losses=losses,
        win_rate=(Decimal(wins) / n).quantize(_RATIO) if n else None,
        profit_factor=(gross_win / gross_loss).quantize(_CENT) if gross_loss > 0 else None,
        expectancy=_mean(pnls),
        net_pnl=sum(pnls, Decimal(0)).quantize(_CENT),
        max_drawdown=max_dd,
        max_drawdown_pct=max_dd_pct,
        avg_entry_slippage_bps=_mean([t.entry_slippage_bps for t in ts]),
        avg_exit_slippage_bps=_mean(exit_slips),
        first_trade=ts[0].entry_ts if ts else None,
        last_trade=ts[-1].exit_ts if ts else None,
    )
