"""Strategy spec: the only form a strategy candidate may take (typed JSON, no code).

A spec is data. It names indicators from a closed set, compares them with a closed
set of operators, and sets a stop, an optional target, a time exit and a risk
fraction. There are no expressions, no free-form formulas, nothing evaluated.
``hypothesis`` text is stored and reported, never interpreted.

Phase 4A strategies are INTRADAY ONLY: every position is flattened before the
session close (owner). Windows may reach back into earlier sessions; those bars are
point-in-time adjusted (``kestrel_core.adjust``) before any indicator sees them.

Indicator meanings (all on completed bars only; value is None until warm):

* price(field)            the bar's open/high/low/close
* sma(period, field)      mean of the last ``period`` values, bar t included
* ema(period, field)      alpha = 2 / (period + 1), seeded with the first value of
                          the warm-up window; warm after ``period`` bars
* ret(period)             close_t / close_{t-period} - 1
* rolling_high(period)    max high of the ``period`` bars BEFORE t (t excluded)
* rolling_low(period)     min low of the ``period`` bars BEFORE t (t excluded)
* atr(period)             mean true range of the last ``period`` bars (simple mean)
* vwap_dist               close_t / session VWAP - 1; session VWAP from bar vwap x
                          volume since the open; None while session volume is 0
* minutes_since_open      (bar end - session open) in minutes
* minutes_to_close        (session close - bar end) in minutes
* const(value)

Daily model values (Phase 5A.2), fixed before the session opens from EARLIER sessions
only and constant all day (kestrel_models.indicators computes them):

* garch_vol               GARCH(1,1) forecast of today's close-to-close volatility, as a
                          fraction (0.012 = 1.2%), refitted on trailing data only
* expected_range_upper    previous close (adjusted) x (1 + multiple x 20-session vol)
* expected_range_lower    previous close (adjusted) x (1 - multiple x 20-session vol)
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from kestrel_core.domain_types import Direction, Symbol
from kestrel_core.sizing import MAX_RISK_FRACTION
from kestrel_core.trades import StrategyId

__all__ = [
    "DAILY_KINDS",
    "MAX_PERIOD",
    "SPEC_VERSION",
    "VOLUME_KINDS",
    "Atr",
    "AtrStop",
    "Comparison",
    "Condition",
    "Const",
    "DailyIndicator",
    "Ema",
    "ExpectedRangeLower",
    "ExpectedRangeUpper",
    "FamilyId",
    "GarchVol",
    "Hypothesis",
    "Indicator",
    "MinutesSinceOpen",
    "MinutesToClose",
    "Op",
    "Operand",
    "PercentStop",
    "Price",
    "PriceField",
    "Ret",
    "RollingHigh",
    "RollingLow",
    "Sma",
    "StopRule",
    "StrategySpec",
    "Target",
    "VwapDist",
    "lookback",
]

SPEC_VERSION: Final = 1
MAX_PERIOD: Final = 390  # one regular session of 1m bars
EMA_WARMUP_MULTIPLE: Final = 4

_FROZEN = ConfigDict(frozen=True, extra="forbid")
Period = Annotated[int, Field(ge=1, le=MAX_PERIOD)]
Period2 = Annotated[int, Field(ge=2, le=MAX_PERIOD)]
# A hypothesis family registered in the trial registry (Phase 4B). Every trial of
# this spec counts against the family AND the global trial count.
FamilyId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{2,63}$")]
Text = Annotated[str, StringConstraints(min_length=20, max_length=1000, strip_whitespace=True)]


class PriceField(StrEnum):
    OPEN = "open"
    HIGH = "high"
    LOW = "low"
    CLOSE = "close"


class Price(BaseModel):
    model_config = _FROZEN
    kind: Literal["price"] = "price"
    field: PriceField = PriceField.CLOSE


class Sma(BaseModel):
    model_config = _FROZEN
    kind: Literal["sma"] = "sma"
    period: Period2
    field: PriceField = PriceField.CLOSE


class Ema(BaseModel):
    model_config = _FROZEN
    kind: Literal["ema"] = "ema"
    period: Period2
    field: PriceField = PriceField.CLOSE


class Ret(BaseModel):
    model_config = _FROZEN
    kind: Literal["ret"] = "ret"
    period: Period


class RollingHigh(BaseModel):
    model_config = _FROZEN
    kind: Literal["rolling_high"] = "rolling_high"
    period: Period


class RollingLow(BaseModel):
    model_config = _FROZEN
    kind: Literal["rolling_low"] = "rolling_low"
    period: Period


class Atr(BaseModel):
    model_config = _FROZEN
    kind: Literal["atr"] = "atr"
    period: Period


class VwapDist(BaseModel):
    model_config = _FROZEN
    kind: Literal["vwap_dist"] = "vwap_dist"


class MinutesSinceOpen(BaseModel):
    model_config = _FROZEN
    kind: Literal["minutes_since_open"] = "minutes_since_open"


class MinutesToClose(BaseModel):
    model_config = _FROZEN
    kind: Literal["minutes_to_close"] = "minutes_to_close"


class Const(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)
    kind: Literal["const"] = "const"
    value: float = Field(ge=-1e9, le=1e9)


class GarchVol(BaseModel):
    model_config = _FROZEN
    kind: Literal["garch_vol"] = "garch_vol"


class ExpectedRangeUpper(BaseModel):
    model_config = _FROZEN
    kind: Literal["expected_range_upper"] = "expected_range_upper"
    multiple: float = Field(gt=0, le=5, allow_inf_nan=False)


class ExpectedRangeLower(BaseModel):
    model_config = _FROZEN
    kind: Literal["expected_range_lower"] = "expected_range_lower"
    multiple: float = Field(gt=0, le=5, allow_inf_nan=False)


DailyIndicator = GarchVol | ExpectedRangeUpper | ExpectedRangeLower
DAILY_KINDS: Final = (GarchVol, ExpectedRangeUpper, ExpectedRangeLower)
# P05 (owner): indicators computed from volume. History is SIP, live data is IEX only, a
# small part of the volume, so their values are NOT comparable live. A flag, not a block.
VOLUME_KINDS: Final = (VwapDist,)

Indicator = (
    Price
    | Sma
    | Ema
    | Ret
    | RollingHigh
    | RollingLow
    | Atr
    | VwapDist
    | MinutesSinceOpen
    | MinutesToClose
    | GarchVol
    | ExpectedRangeUpper
    | ExpectedRangeLower
)
Operand = Annotated[Indicator | Const, Field(discriminator="kind")]


def lookback(ind: Indicator | Const) -> int:
    """Completed bars needed (bar t included) before the value is defined."""
    if isinstance(ind, Sma):
        return ind.period
    if isinstance(ind, Ema):
        return ind.period * EMA_WARMUP_MULTIPLE
    if isinstance(ind, Atr | Ret | RollingHigh | RollingLow):
        return ind.period + 1  # ATR needs the prior close; the others the bar before
    return 1


class Op(StrEnum):
    GT = "gt"
    GE = "ge"
    LT = "lt"
    LE = "le"
    CROSSES_ABOVE = "crosses_above"  # prev left <= prev right and left > right
    CROSSES_BELOW = "crosses_below"  # prev left >= prev right and left < right


class Comparison(BaseModel):
    model_config = _FROZEN
    left: Operand
    op: Op
    right: Operand

    @model_validator(mode="after")
    def _not_trivial(self) -> Self:
        if isinstance(self.left, Const) and isinstance(self.right, Const):
            raise ValueError("comparing two constants is not a rule")
        return self


class Condition(BaseModel):
    """All comparisons must hold (logical AND). A None operand makes it false."""

    model_config = _FROZEN
    all_of: tuple[Comparison, ...] = Field(min_length=1, max_length=8)


class AtrStop(BaseModel):
    model_config = _FROZEN
    kind: Literal["atr"] = "atr"
    period: Period
    multiple: Decimal = Field(gt=0, le=20)


class PercentStop(BaseModel):
    model_config = _FROZEN
    kind: Literal["percent"] = "percent"
    pct: Decimal = Field(gt=0, le=20)  # percent of the signal close


StopRule = Annotated[AtrStop | PercentStop, Field(discriminator="kind")]


class Target(BaseModel):
    model_config = _FROZEN
    r_multiple: Decimal = Field(gt=0, le=20)  # target distance = r x stop distance


class Hypothesis(BaseModel):
    """Who is on the other side, and why the edge should persist (CLAUDE.md)."""

    model_config = _FROZEN
    counterparty: Text
    why_persists: Text


class StrategySpec(BaseModel):
    model_config = _FROZEN

    spec_version: Literal[1] = 1
    strategy_id: StrategyId
    family_id: FamilyId
    hypothesis: Hypothesis
    universe: tuple[Symbol, ...] = Field(min_length=1, max_length=20)
    bar_minutes: Literal[1, 5]
    direction: Direction
    entry: Condition
    exit: Condition | None = None
    stop: StopRule
    target: Target | None = None
    max_bars_held: int | None = Field(default=None, ge=1, le=MAX_PERIOD)
    entry_start_minutes: int = Field(default=0, ge=0, le=MAX_PERIOD)  # after the open
    entry_cutoff_minutes: int = Field(default=0, ge=0, le=MAX_PERIOD)  # before the close
    max_entries_per_day: int = Field(default=1, ge=1, le=20)  # per symbol
    risk_fraction: Decimal = Field(gt=0, le=MAX_RISK_FRACTION)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if len(set(self.universe)) != len(self.universe):
            raise ValueError("universe has duplicate symbols")
        return self

    def operands(self) -> list[Indicator | Const]:
        out: list[Indicator | Const] = []
        for cond in (self.entry, self.exit):
            if cond is not None:
                for c in cond.all_of:
                    out += [c.left, c.right]
        if isinstance(self.stop, AtrStop):
            out.append(Atr(period=self.stop.period))
        return out

    @property
    def not_live_comparable(self) -> tuple[str, ...]:
        """Kinds of the volume-based indicators this spec uses (P05); empty = none."""
        return tuple(sorted({o.kind for o in self.operands() if isinstance(o, VOLUME_KINDS)}))

    @property
    def uses_daily(self) -> bool:
        """True if the engine needs daily model values (kestrel_models.indicators)."""
        return any(isinstance(o, DAILY_KINDS) for o in self.operands())

    @property
    def warmup_bars(self) -> int:
        """Completed bars of history the engine keeps and re-seeds from each session."""
        return max(lookback(o) for o in self.operands())

    def canonical_json(self) -> str:
        return json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))

    def spec_hash(self) -> str:
        return hashlib.sha256(self.canonical_json().encode()).hexdigest()
