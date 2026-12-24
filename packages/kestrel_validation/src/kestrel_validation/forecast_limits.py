"""Range limits on what enters a forecast, a ledger entry or a score (audit C). They are part
of the reviewed settings (forecast_settings.py)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from pydantic import BaseModel, ConfigDict

from kestrel_models.base import DailySeries
from kestrel_models.forecaster import Target

__all__ = ["LIMITS", "Limits"]

_FROZEN = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class Limits(BaseModel):
    """Wide on purpose: only a unit or price error leaves them, never a market move."""

    model_config = _FROZEN
    max_abs_return: float = 50.0  # percent, one session
    min_variance: float = 1e-3  # percent squared: a session with 0.03% volatility
    max_variance: float = 2500.0  # percent squared: 50%

    def problem(self, s: DailySeries) -> str | None:
        """Which session breaks a limit. Never the value: the text may reach a log."""
        for d, r, v in zip(s.days, s.ret, s.rv, strict=True):
            if not abs(r) <= self.max_abs_return:
                return f"{s.symbol} {d}: return out of range"
            if not self.min_variance <= v <= self.max_variance:
                return f"{s.symbol} {d}: realized variance out of range"
        return None

    def forecast_problem(self, symbol: str, values: Mapping[Target, float]) -> str | None:
        v = values.get("rv")
        if v is not None and not self.min_variance <= v <= self.max_variance:
            return f"{symbol}: variance forecast out of range"
        return None


LIMITS: Final = Limits()
