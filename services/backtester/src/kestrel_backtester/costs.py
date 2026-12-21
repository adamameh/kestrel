"""Cost and fill-quality model for the backtester.

Per-symbol costs, in basis points of the reference price, per side:

* ``half_spread_bps`` + ``slippage_bps``  price impact on every market fill
  (entries, rule/time/EOD exits, triggered stops); worse for us, rounded to the
  cent in the adverse direction.
* ``commission_bps``  fee on notional, both sides.
* ``sell_fee_bps``    fee on notional, sell side only (regulatory fees).

Stress level k in {1, 2, 3} multiplies every cost (CLAUDE.md: cost stress 1x/2x/3x).

Stale / thin prints (Phase 3B finding: TLT and GLD are thin at 1m): a fill bar
with few trades, or a fill that is not on the bar right after the decision (the
bars in between are missing), gets its impact multiplied. An ENTRY whose next bar
is missing is cancelled (a one-bar time-in-force; do not chase). A thin next bar
does NOT cancel an entry: its trade count is only known at that bar's end, so
using it to choose which trades happen would be lookahead (review finding); it
only raises the cost. Exits are never cancelled: they fill at the next bar that
exists, with the multipliers; an exit with no later bar in the session fills at
the last close with the gap multiplier.

Targets are limit orders: no impact; they fill at the target only when the bar
trades THROUGH it (high > target for a long), or at a better open.

The real-data CLI refuses to run unless the cost file carries ``approved_by`` and
``approved_on`` (owner approves the numbers before any real-data backtest).
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from kestrel_core.bars import Bar
from kestrel_core.domain_types import Symbol
from kestrel_core.trades import BPS, OrderSide

__all__ = [
    "STRESS_LEVELS",
    "CostError",
    "CostModel",
    "StalePolicy",
    "SymbolCosts",
    "fees",
    "load_cost_model",
    "market_fill",
]

STRESS_LEVELS: Final = (1, 2, 3)
_CENT: Final = Decimal("0.01")
Bps = Annotated[Decimal, Field(ge=0, le=500)]
_FROZEN = ConfigDict(frozen=True, extra="forbid")


class CostError(ValueError):
    """Cost configuration is missing for a symbol, unapproved, or invalid."""


class SymbolCosts(BaseModel):
    model_config = _FROZEN
    commission_bps: Bps
    half_spread_bps: Bps
    slippage_bps: Bps
    sell_fee_bps: Bps


class StalePolicy(BaseModel):
    model_config = _FROZEN
    thin_trades_1m: int = Field(ge=0)
    thin_trades_5m: int = Field(ge=0)
    thin_multiplier: Decimal = Field(ge=1, le=10)
    gap_multiplier: Decimal = Field(ge=1, le=10)

    def is_thin(self, bar: Bar) -> bool:
        limit = self.thin_trades_1m if bar.minutes == 1 else self.thin_trades_5m
        return bar.trade_count < limit

    def multiplier(self, bar: Bar, expected_ts: datetime | None) -> Decimal:
        """Impact multiplier for a fill on ``bar``; ``expected_ts`` is where the fill
        should have been (the bar right after the decision / previous bar)."""
        m = Decimal(1)
        if self.is_thin(bar):
            m *= self.thin_multiplier
        if expected_ts is not None and bar.ts != expected_ts:
            m *= self.gap_multiplier
        return m


class CostModel(BaseModel):
    model_config = _FROZEN
    version: Literal[1] = 1
    symbols: dict[Symbol, SymbolCosts]
    stale: StalePolicy
    approved_by: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = None
    approved_on: date | None = None
    note: Annotated[str, StringConstraints(max_length=1000)] | None = None

    @property
    def approved(self) -> bool:
        return self.approved_by is not None and self.approved_on is not None

    def for_symbol(self, symbol: str) -> SymbolCosts:
        try:
            return self.symbols[symbol]
        except KeyError:
            raise CostError(f"no cost entry for {symbol}; refusing to assume zero") from None

    def cost_hash(self) -> str:
        blob = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()


def load_cost_model(path: Path) -> CostModel:
    return CostModel.model_validate_json(path.read_text())


def _check_stress(stress: int) -> None:
    if stress not in STRESS_LEVELS:
        raise CostError(f"stress must be one of {STRESS_LEVELS}")


def market_fill(
    side: OrderSide, ref: Decimal, costs: SymbolCosts, *, stress: int, multiplier: Decimal
) -> Decimal:
    """Fill price of a market order referenced at ``ref`` (open or stop level)."""
    _check_stress(stress)
    bps = (costs.half_spread_bps + costs.slippage_bps) * stress * multiplier
    if side is OrderSide.BUY:
        return (ref * (1 + bps / BPS)).quantize(_CENT, rounding=ROUND_CEILING)
    px = (ref * (1 - bps / BPS)).quantize(_CENT, rounding=ROUND_FLOOR)
    if px <= 0:
        raise CostError("costs push the fill price to zero")
    return px


def fees(side: OrderSide, price: Decimal, qty: int, costs: SymbolCosts, *, stress: int) -> Decimal:
    _check_stress(stress)
    bps = costs.commission_bps + (costs.sell_fee_bps if side is OrderSide.SELL else 0)
    return (price * qty * bps * stress / BPS).quantize(_CENT, rounding=ROUND_CEILING)
