"""A frozen forecaster: one model fitted per symbol, turned into scored targets.

Targets for the next session (definitions owned by governance, forecast_ledger.py):

* ``up``          P(close-to-close return > 0)
* ``inside_1``    P(|return| <= 1.00 x the 20-session rolling std at the cutoff)
* ``inside_165``  P(|return| <= 1.65 x the same)
* ``vol_high``    P(realized variance > the symbol's fixed pre-holdout cut)
* ``rv``          realized variance itself (percent squared)

A variance forecast v becomes a probability through the fit window's own empirical
distribution of |return|/sqrt(v) and rv/v (a quantile grid), not a normal curve.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from kestrel_models import MODELS
from kestrel_models.base import P_MAX, P_MIN, DailySeries, FitError, Fitted

__all__ = ["BANDS", "Calibration", "FrozenForecaster", "Target", "band_variance", "freeze"]

Target = Literal["up", "inside_1", "inside_165", "vol_high", "rv"]
BANDS: Final[dict[Target, float]] = {"inside_1": 1.0, "inside_165": 1.65}
GRID: Final = 40  # quantile steps
_FROZEN = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class Calibration(BaseModel):
    model_config = _FROZEN
    abs_z: tuple[float, ...] = Field(min_length=GRID + 1, max_length=GRID + 1)
    rv_ratio: tuple[float, ...] = Field(min_length=GRID + 1, max_length=GRID + 1)


def _grid(xs: Sequence[float]) -> tuple[float, ...]:
    s = sorted(xs)
    out = []
    for k in range(GRID + 1):
        pos = k / GRID * (len(s) - 1)
        lo = min(int(pos), len(s) - 2)
        out.append(s[lo] + (s[lo + 1] - s[lo]) * (pos - lo))
    return tuple(out)


def _cdf(grid: Sequence[float], x: float) -> float:
    """Share of the calibration sample <= x, linear between grid points."""
    if x < grid[0]:
        return 0.0
    if x >= grid[-1]:
        return 1.0
    k = next(i for i in range(GRID) if grid[i] <= x < grid[i + 1])
    return (k + (x - grid[k]) / (grid[k + 1] - grid[k])) / GRID


def band_variance(h: DailySeries) -> float:
    """The band's variance: the 20-session rolling estimate at the cutoff."""
    m = MODELS["rolling_std"]
    return m.predict({}, h) if len(h) >= m.min_history else math.nan


class FrozenForecaster(BaseModel):
    model_config = _FROZEN

    forecaster_id: str = Field(pattern=r"^[a-z][a-z0-9_]{2,40}$")
    targets: tuple[Target, ...] = Field(min_length=1)
    fits: dict[str, Fitted] = Field(min_length=1)
    calibration: dict[str, Calibration] = Field(default_factory=dict)
    vol_cut: dict[str, float] = Field(default_factory=dict)

    @property
    def model(self) -> str:
        (name,) = {f.model for f in self.fits.values()}
        return name

    @property
    def version(self) -> str:
        blob = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()

    @property
    def min_history(self) -> int:
        need = MODELS[self.model].min_history
        band = MODELS["rolling_std"].min_history
        return max(need, band) if set(self.targets) & set(BANDS) else need

    def forecast(self, h: DailySeries) -> dict[Target, float]:
        """Every target for the session after ``h``."""
        if len(h) < self.min_history:
            raise FitError(f"{self.forecaster_id}: {len(h)} sessions, needs {self.min_history}")
        fit = self.fits[h.symbol]
        v = MODELS[fit.model].forecast(fit, h)
        out: dict[Target, float] = {}
        for t in self.targets:
            if t in ("up", "rv"):
                out[t] = v
                continue
            c = self.calibration[h.symbol]
            if t == "vol_high":
                p = 1 - _cdf(c.rv_ratio, self.vol_cut[h.symbol] / v)
            else:
                p = _cdf(c.abs_z, BANDS[t] * math.sqrt(band_variance(h) / v))
            out[t] = min(P_MAX, max(P_MIN, p))
        return out


def freeze(
    forecaster_id: str,
    model: str,
    targets: Sequence[Target],
    series: Sequence[DailySeries],
    vol_cut: Mapping[str, float],
) -> FrozenForecaster:
    """Fit once on ``series`` (the caller passes the final fit window) and freeze."""
    m = MODELS[model]
    if any((t == "up") != (m.kind == "prob_up") for t in targets):
        raise FitError(f"{model} cannot forecast {tuple(targets)}")
    fits, calib = {}, {}
    for s in series:
        fit = m.fit(s)
        fits[s.symbol] = fit
        if m.kind == "variance":
            # In-sample one-step forecasts: the parameters saw this window, the
            # forward sessions never did.
            z, u = [], []
            for i in range(m.min_history, len(s)):
                v = m.predict(fit.params, s.slice(max(0, i - 250), i))
                z.append(abs(s.ret[i]) / math.sqrt(v))
                u.append(s.rv[i] / v)
            calib[s.symbol] = Calibration(abs_z=_grid(z), rv_ratio=_grid(u))
    return FrozenForecaster(
        forecaster_id=forecaster_id, targets=tuple(targets), fits=fits, calibration=calib,
        vol_cut=dict(vol_cut) if "vol_high" in targets else {},
    )  # fmt: skip
