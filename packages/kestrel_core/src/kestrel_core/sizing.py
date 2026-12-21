"""Risk-based position sizing.

``qty = floor(equity * risk_fraction / |entry - stop|)``, then capped by max notional
and buying power. Whole shares only; every rounding step goes DOWN so the result can
never risk more than the budget at the stop price.

Gap risk is NOT modelled here: a stop that gaps through can lose more than the
budget. The risk-bucket layer and the drawdown breaker are the defence for that.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal, localcontext
from enum import StrEnum
from typing import Final

from kestrel_core.domain_types import Direction, require_decimal
from kestrel_core.errors import SizingError

__all__ = [
    "MAX_RISK_FRACTION",
    "BindingCap",
    "SizingConstraints",
    "SizingResult",
    "floor_div",
    "size_position",
]

# Sanity ceiling, enforced in code: no single position may budget more than 5% of
# equity at its stop, whatever a strategy spec asks for.
MAX_RISK_FRACTION: Final = Decimal("0.05")


class BindingCap(StrEnum):
    RISK = "risk"
    MAX_NOTIONAL = "max_notional"
    BUYING_POWER = "buying_power"


@dataclass(frozen=True)
class SizingConstraints:
    max_notional: Decimal | None = None
    buying_power: Decimal | None = None

    def __post_init__(self) -> None:
        for name in ("max_notional", "buying_power"):
            v = getattr(self, name)
            if v is not None and require_decimal(name, v) < 0:
                raise SizingError(f"{name} must be >= 0")


@dataclass(frozen=True)
class SizingResult:
    qty: int
    risk_per_share: Decimal
    risk_budget: Decimal
    risk_amount: Decimal  # qty * risk_per_share; always <= risk_budget
    notional: Decimal
    binding: BindingCap


def floor_div(numerator: Decimal, denominator: Decimal) -> int:
    """floor(numerator / denominator) as int, with enough precision to be exact."""
    if denominator <= 0:
        raise SizingError("denominator must be > 0")
    if numerator <= 0:
        return 0
    with localcontext() as ctx:
        ctx.prec = 60
        return int((numerator / denominator).to_integral_value(rounding=ROUND_FLOOR))


def size_position(  # noqa: PLR0913 - keyword-only; every input is required
    *,
    equity: Decimal,
    risk_fraction: Decimal,
    entry: Decimal,
    stop: Decimal,
    direction: Direction,
    constraints: SizingConstraints | None = None,
) -> SizingResult:
    equity = require_decimal("equity", equity)
    risk_fraction = require_decimal("risk_fraction", risk_fraction)
    entry = require_decimal("entry", entry)
    stop = require_decimal("stop", stop)
    if equity <= 0:
        raise SizingError("equity must be > 0")
    if not Decimal(0) < risk_fraction <= MAX_RISK_FRACTION:
        raise SizingError(f"risk_fraction must be in (0, {MAX_RISK_FRACTION}]")
    if entry <= 0 or stop <= 0:
        raise SizingError("entry and stop must be > 0")
    if direction is Direction.LONG and not stop < entry:
        raise SizingError("long stop must be below entry")
    if direction is Direction.SHORT and not stop > entry:
        raise SizingError("short stop must be above entry")
    c = constraints or SizingConstraints()

    risk_per_share = abs(entry - stop)
    risk_budget = equity * risk_fraction
    candidates: list[tuple[int, BindingCap]] = [
        (floor_div(risk_budget, risk_per_share), BindingCap.RISK)
    ]
    if c.max_notional is not None:
        candidates.append((floor_div(c.max_notional, entry), BindingCap.MAX_NOTIONAL))
    if c.buying_power is not None:
        candidates.append((floor_div(c.buying_power, entry), BindingCap.BUYING_POWER))
    qty, binding = min(candidates, key=lambda x: x[0])  # first minimum wins ties
    return SizingResult(
        qty=qty,
        risk_per_share=risk_per_share,
        risk_budget=risk_budget,
        risk_amount=risk_per_share * qty,
        notional=entry * qty,
        binding=binding,
    )
