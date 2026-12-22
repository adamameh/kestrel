"""One interface for every statistical model (Phase 5A.2, owner).

``Model.fit(series up to t)`` returns a frozen ``Fitted``; ``Fitted.forecast(history)``
gives the forecast for the session after ``history`` ends. The same object serves the
forecasters, the spec indicators and (later) risk inputs.

* A fit sees only the series it is given; a forecast sees only ``history``. Neither
  can reach a later day: the caller slices, and the walk-forward tests prove it.
* ``Fitted.version`` hashes the model, its code revision, hyperparameters, fitted
  parameters, training data and library versions. Any change is a new version.
* Fitting may use arch/statsmodels. Forecasting is plain arithmetic on the stored
  parameters, so a frozen model gives the same forecast on any machine.

Units: returns are log returns in PERCENT; variances are percent squared per session.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import itertools
import json
import math
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import ClassVar, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["DailySeries", "FitError", "Fitted", "Kind", "Model", "library_versions"]

Kind = Literal["variance", "prob_up"]
_LIBRARIES: Final = ("arch", "numpy", "scipy", "statsmodels")
P_MIN: Final = 0.01  # probabilities are bounded so one miss cannot cost infinite log loss
P_MAX: Final = 0.99


class FitError(ValueError):
    """The model cannot be fitted or evaluated on this data (never guess a value)."""


@dataclass(frozen=True)
class DailySeries:
    """Per-session close-to-close log return and realized variance, oldest first."""

    symbol: str
    days: tuple[date, ...]
    ret: tuple[float, ...]
    rv: tuple[float, ...]

    def __post_init__(self) -> None:
        if not len(self.days) == len(self.ret) == len(self.rv):
            raise ValueError("days, ret and rv must have equal length")
        if any(b <= a for a, b in itertools.pairwise(self.days)):
            raise ValueError("days must increase")
        if not all(math.isfinite(x) for x in (*self.ret, *self.rv)):
            raise ValueError("non-finite value in the series")
        if any(v <= 0 for v in self.rv):
            raise ValueError("realized variance must be > 0")

    def __len__(self) -> int:
        return len(self.days)

    def slice(self, start: int, stop: int) -> DailySeries:
        """A contiguous part. Already validated, so the checks are not repeated (the
        walk-forward slices once per forecast)."""
        s = slice(start, stop)
        out = object.__new__(DailySeries)
        for k, v in (("symbol", self.symbol), ("days", self.days[s]),
                     ("ret", self.ret[s]), ("rv", self.rv[s])):  # fmt: skip
            object.__setattr__(out, k, v)
        return out

    def data_hash(self) -> str:
        blob = json.dumps(
            [self.symbol, [d.isoformat() for d in self.days], self.ret, self.rv],
            separators=(",", ":"),
        )
        return hashlib.sha256(blob.encode()).hexdigest()


def library_versions() -> dict[str, str]:
    return {p: importlib.metadata.version(p) for p in _LIBRARIES}


class Model(ABC):
    """Stateless recipe. Subclasses set the class attributes and two methods."""

    name: ClassVar[str]
    kind: ClassVar[Kind]
    revision: ClassVar[int] = 1  # bump when the code changes the numbers
    min_fit: ClassVar[int]
    min_history: ClassVar[int]

    @property
    def hyper(self) -> dict[str, float]:
        return {}

    @abstractmethod
    def _fit(self, s: DailySeries) -> dict[str, float]: ...

    @abstractmethod
    def predict(self, params: Mapping[str, float], h: DailySeries) -> float: ...

    def fit(self, s: DailySeries) -> Fitted:
        if len(s) < self.min_fit:
            raise FitError(f"{self.name}: {len(s)} sessions, needs {self.min_fit}")
        params = {k: float(v) for k, v in self._fit(s).items()}
        if not all(math.isfinite(v) for v in params.values()):
            raise FitError(f"{self.name}: non-finite parameter")
        return Fitted(
            model=self.name, revision=self.revision, hyper=self.hyper, params=params,
            symbol=s.symbol, fit_first=s.days[0], fit_through=s.days[-1],
            data_hash=s.data_hash(), libraries=library_versions(),
        )  # fmt: skip

    def forecast(self, fitted: Fitted, history: DailySeries) -> float:
        """Forecast for the session after ``history`` (horizon: one session)."""
        if (fitted.model, fitted.revision, fitted.hyper) != (self.name, self.revision, self.hyper):
            raise FitError(f"parameters of {fitted.model} r{fitted.revision} given to {self.name}")
        if fitted.symbol != history.symbol:
            raise FitError(f"parameters of {fitted.symbol} used on {history.symbol}")
        if len(history) < self.min_history:
            raise FitError(f"{self.name}: {len(history)} sessions, needs {self.min_history}")
        if history.days[-1] < fitted.fit_through:
            raise FitError("parameters were fitted on data after the forecast time")
        v = self.predict(fitted.params, history)
        if self.kind == "prob_up":
            return min(P_MAX, max(P_MIN, v))
        if not (math.isfinite(v) and v > 0):
            raise FitError(f"{self.name}: variance forecast {v} is not positive")
        return v


class Fitted(BaseModel):
    """Frozen parameters. ``fit_through`` is the last session the fit saw."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    model: str
    revision: int = Field(ge=1)
    hyper: dict[str, float]
    params: dict[str, float]
    symbol: str
    fit_first: date
    fit_through: date
    data_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    libraries: dict[str, str]

    @property
    def version(self) -> str:
        blob = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()
