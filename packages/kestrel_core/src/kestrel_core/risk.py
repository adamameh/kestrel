"""Risk buckets: correlated instruments share one open-risk cap.

Open risk of a position = qty * |current price - stop| (computed by the caller from
broker state). Caps are fractions of current equity. A new position is checked
against BOTH its bucket cap and the portfolio cap and is approved, shrunk to fit,
or rejected. A symbol with no bucket mapping is rejected (fail safe).
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, model_validator

from kestrel_core.domain_types import BucketId, Symbol, require_decimal
from kestrel_core.sizing import floor_div

__all__ = ["RiskBook", "RiskBucketConfig", "RiskCheckResult", "RiskDecision"]


class RiskBucketConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    symbol_buckets: dict[Symbol, BucketId]
    bucket_cap_fractions: dict[BucketId, Decimal]
    portfolio_cap_fraction: Decimal

    @model_validator(mode="after")
    def _check(self) -> Self:
        if not Decimal(0) < self.portfolio_cap_fraction <= Decimal(1):
            raise ValueError("portfolio_cap_fraction must be in (0, 1]")
        for b, cap in self.bucket_cap_fractions.items():
            if not Decimal(0) < cap <= self.portfolio_cap_fraction:
                raise ValueError(f"bucket {b} cap must be in (0, portfolio cap]")
        missing = set(self.symbol_buckets.values()) - set(self.bucket_cap_fractions)
        if missing:
            raise ValueError(f"buckets without a cap: {sorted(missing)}")
        return self


class RiskDecision(StrEnum):
    APPROVE = "approve"
    SHRINK = "shrink"
    REJECT = "reject"


@dataclass(frozen=True)
class RiskCheckResult:
    decision: RiskDecision
    qty: int
    bucket: str | None
    room: Decimal  # risk dollars available before this position
    reason: str


class RiskBook:
    """Tracks open risk per symbol and checks new positions against caps."""

    def __init__(self, config: RiskBucketConfig) -> None:
        self._config = config
        self._open: dict[str, Decimal] = {}
        self._lock = threading.Lock()

    def bucket_of(self, symbol: str) -> str | None:
        return self._config.symbol_buckets.get(symbol)

    def set_open_risk(self, symbol: str, amount: Decimal) -> None:
        amount = require_decimal("amount", amount)
        if amount < 0:
            raise ValueError("open risk must be >= 0")
        if self.bucket_of(symbol) is None:
            raise ValueError(f"symbol {symbol!r} has no risk bucket")
        with self._lock:
            if amount == 0:
                self._open.pop(symbol, None)
            else:
                self._open[symbol] = amount

    def close(self, symbol: str) -> None:
        with self._lock:
            self._open.pop(symbol, None)

    def bucket_open_risk(self, bucket: str) -> Decimal:
        with self._lock:
            return sum(
                (r for s, r in self._open.items() if self.bucket_of(s) == bucket), Decimal(0)
            )

    def total_open_risk(self) -> Decimal:
        with self._lock:
            return sum(self._open.values(), Decimal(0))

    def check(
        self, *, equity: Decimal, symbol: str, qty: int, risk_per_share: Decimal
    ) -> RiskCheckResult:
        equity = require_decimal("equity", equity)
        risk_per_share = require_decimal("risk_per_share", risk_per_share)
        bucket = self.bucket_of(symbol)
        if bucket is None:
            return RiskCheckResult(RiskDecision.REJECT, 0, None, Decimal(0), "unmapped symbol")
        if equity <= 0 or qty <= 0 or risk_per_share <= 0:
            return RiskCheckResult(RiskDecision.REJECT, 0, bucket, Decimal(0), "invalid input")
        bucket_room = equity * self._config.bucket_cap_fractions[bucket] - self.bucket_open_risk(
            bucket
        )
        port_room = equity * self._config.portfolio_cap_fraction - self.total_open_risk()
        room = min(bucket_room, port_room)
        limiter = "bucket cap" if bucket_room <= port_room else "portfolio cap"
        max_qty = floor_div(room, risk_per_share) if room > 0 else 0
        if max_qty >= qty:
            return RiskCheckResult(RiskDecision.APPROVE, qty, bucket, room, "within caps")
        if max_qty >= 1:
            return RiskCheckResult(RiskDecision.SHRINK, max_qty, bucket, room, limiter)
        return RiskCheckResult(RiskDecision.REJECT, 0, bucket, room, limiter)
