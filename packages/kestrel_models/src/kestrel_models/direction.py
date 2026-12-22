"""P(next close-to-close return > 0), simplest first. A zero return is not "up"."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import ClassVar, Final

import numpy as np

from kestrel_models.base import DailySeries, FitError, Kind, Model

__all__ = ["BaseRate", "CoinFlip", "Momentum"]

LOOKBACK: Final = 20


class CoinFlip(Model):
    name = "coin_flip"
    kind: ClassVar[Kind] = "prob_up"
    min_fit = 1
    min_history = 1

    def _fit(self, s: DailySeries) -> dict[str, float]:  # noqa: ARG002 - nothing to fit
        return {}

    def predict(self, params: Mapping[str, float], h: DailySeries) -> float:  # noqa: ARG002
        return 0.5


class BaseRate(Model):
    name = "base_rate"
    kind: ClassVar[Kind] = "prob_up"
    min_fit = 250
    min_history = 1

    def _fit(self, s: DailySeries) -> dict[str, float]:
        return {"p": sum(r > 0 for r in s.ret) / len(s)}

    def predict(self, params: Mapping[str, float], h: DailySeries) -> float:  # noqa: ARG002
        return params["p"]


def _sigmoid(x: float) -> float:
    return 1 / (1 + math.exp(-max(-30.0, min(30.0, x))))


class Momentum(Model):
    """Logit of "up" on the last 20 sessions' return over its own volatility. With a
    zero slope it is the base rate, so the two are nested."""

    name = "momentum"
    kind: ClassVar[Kind] = "prob_up"
    min_fit = 250
    min_history = LOOKBACK

    @property
    def hyper(self) -> dict[str, float]:
        return {"lookback": LOOKBACK}

    @staticmethod
    def _x(ret: Sequence[float]) -> float:
        w = ret[-LOOKBACK:]
        ss = math.fsum(r * r for r in w)
        return math.fsum(w) / math.sqrt(ss) if ss > 0 else 0.0

    def _fit(self, s: DailySeries) -> dict[str, float]:
        n = len(s)
        x = np.array([[1.0, self._x(s.ret[i - LOOKBACK : i])] for i in range(LOOKBACK, n)])
        y = np.array([1.0 if r > 0 else 0.0 for r in s.ret[LOOKBACK:]])
        b = np.zeros(2)
        for _ in range(50):  # Newton steps on a concave likelihood
            p = 1 / (1 + np.exp(-np.clip(x @ b, -30, 30)))
            hess = (x * (p * (1 - p))[:, None]).T @ x
            try:
                step = np.linalg.solve(hess, x.T @ (y - p))
            except np.linalg.LinAlgError as exc:
                raise FitError("momentum: singular fit") from exc
            b = b + step
            if float(np.abs(step).max()) < 1e-10:
                return {"a": b[0], "b": b[1]}
        raise FitError("momentum: the fit did not converge")

    def predict(self, params: Mapping[str, float], h: DailySeries) -> float:
        return _sigmoid(params["a"] + params["b"] * self._x(h.ret))
