"""Statistical forecasting models (Phase 5A.2). No LLM, no network, no order path."""

from __future__ import annotations

from typing import Final

from kestrel_models.base import DailySeries, FitError, Fitted, Model
from kestrel_models.direction import BaseRate, CoinFlip, Momentum
from kestrel_models.volatility import (
    ConstantVar,
    Egarch,
    Ewma,
    Garch11,
    GjrGarch,
    HarRv,
    HarRvLog,
    RollingStd,
)

__all__ = ["MODELS", "DailySeries", "FitError", "Fitted", "Model"]

MODELS: Final[dict[str, Model]] = {
    m.name: m
    for m in (
        ConstantVar(), RollingStd(), Ewma(), Garch11(), GjrGarch(), Egarch(), HarRv(), HarRvLog(),
        CoinFlip(), BaseRate(), Momentum(),
    )
}  # fmt: skip
