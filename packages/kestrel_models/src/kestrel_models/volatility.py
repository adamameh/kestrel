"""Next-session variance models, simplest first. Zero-mean daily returns throughout."""

from __future__ import annotations

import math
import warnings
from collections.abc import Iterator, Mapping, Sequence
from typing import ClassVar, Final, Literal

import numpy as np
from arch import arch_model

from kestrel_models.base import DailySeries, FitError, Kind, Model

__all__ = [
    "ConstantVar",
    "Egarch",
    "Ewma",
    "Garch11",
    "GjrGarch",
    "HarRv",
    "HarRvLog",
    "RollingStd",
]

WINDOW: Final = 20
MONTH: Final = 22
_ABS_Z: Final = math.sqrt(2.0 / math.pi)  # E|z| of a standard normal
_TOL: Final = 1e-6  # the optimizer meets its constraints only this closely
# GARCH/GJR persistence may exceed 1 by this: optimizer rounding (at most 1e-5 in 15,000
# simulated fits), harmless in a linear recursion with beta below 1.
_PERSISTENCE_TOL: Final = 1e-3
# EGARCH log variance stays within this of the fit window's: volatility 100 times higher
# or lower. No market gets there, so touching it means the model blew up.
_LOG_SPAN: Final = math.log(1e4)


def _mean_square(xs: Sequence[float]) -> float:
    return math.fsum(x * x for x in xs) / len(xs)


class ConstantVar(Model):
    """The variance of the whole fit window: no volatility dynamics at all."""

    name = "constant_var"
    kind: ClassVar[Kind] = "variance"
    min_fit = 250
    min_history = 1

    def _fit(self, s: DailySeries) -> dict[str, float]:
        return {"v": _mean_square(s.ret)}

    def predict(self, params: Mapping[str, float], h: DailySeries) -> float:  # noqa: ARG002
        return params["v"]


class RollingStd(Model):
    name = "rolling_std"
    kind: ClassVar[Kind] = "variance"
    min_fit = WINDOW
    min_history = WINDOW

    @property
    def hyper(self) -> dict[str, float]:
        return {"window": WINDOW}

    def _fit(self, s: DailySeries) -> dict[str, float]:  # noqa: ARG002 - nothing to fit
        return {}

    def predict(self, params: Mapping[str, float], h: DailySeries) -> float:  # noqa: ARG002
        return _mean_square(h.ret[-WINDOW:])


class Ewma(Model):
    """RiskMetrics: v' = lam v + (1 - lam) r^2 with lam fixed at 0.94, not fitted."""

    name = "ewma"
    kind: ClassVar[Kind] = "variance"
    min_fit = WINDOW
    min_history = WINDOW
    LAM: Final = 0.94

    @property
    def hyper(self) -> dict[str, float]:
        return {"lam": self.LAM}

    def _fit(self, s: DailySeries) -> dict[str, float]:  # noqa: ARG002 - nothing to fit
        return {}

    def predict(self, params: Mapping[str, float], h: DailySeries) -> float:  # noqa: ARG002
        v = _mean_square(h.ret[:WINDOW])
        for r in h.ret:
            v = self.LAM * v + (1 - self.LAM) * r * r
        return v


class _Arch(Model):
    """Gaussian QML fit by ``arch``; the forecast recursion below is our own and is
    tested against arch's. It starts at the fit window's variance ``v0``.

    A converged but unusable solution (``_problem``) is rejected and the next fixed start
    is tried; if none is left the fit fails."""

    kind: ClassVar[Kind] = "variance"
    min_fit = 500
    min_history = MONTH
    vol: ClassVar[Literal["garch", "egarch"]] = "garch"
    asym: ClassVar[int] = 0

    def solutions(self, s: DailySeries) -> Iterator[dict[str, float]]:
        """Every converged optimum, unchecked, in the fixed order of the starts."""
        v0 = _mean_square(s.ret)
        if v0 <= 0:
            raise FitError(f"{self.name}: every return is zero")
        y = np.asarray(s.ret, dtype=float)
        am = arch_model(y, mean="zero", vol=self.vol, p=1, o=self.asym, q=1,
                        dist="normal", rescale=False)  # fmt: skip
        for start in (None, *self._starts(v0)):
            x0 = None if start is None else np.array(start)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")  # convergence is checked just below
                res = am.fit(disp="off", show_warning=False, starting_values=x0)
            if res.convergence_flag != 0:
                continue
            p = {k.replace("[1]", ""): float(v) for k, v in zip(am._all_parameter_names(),
                 np.asarray(res.params), strict=True)}  # fmt: skip
            yield {**p, "v0": v0, "bic": float(res.bic), "loglik": float(res.loglikelihood)}

    def _fit(self, s: DailySeries) -> dict[str, float]:
        why = "the optimizer did not converge"
        for p in self.solutions(s):
            problem = self._problem(p, s)
            if problem is None:
                return p
            why = problem
        raise FitError(f"{self.name}: {why}")

    def _problem(self, p: Mapping[str, float], s: DailySeries) -> str | None:  # noqa: ARG002
        """GARCH and GJR: with these limits the variance is a weighted sum of past squared
        returns with weights that never grow, so it can neither explode nor turn negative.
        Persistence of exactly 1 (integrated GARCH) is allowed: one-step forecasts exist."""
        gamma = p.get("gamma", 0.0)
        if not all(math.isfinite(x) for x in p.values()):
            return "non-finite parameter"
        if p["omega"] < 0 or min(p["alpha"], p["alpha"] + gamma, p["beta"]) < -_TOL:
            return "a negative variance weight"
        if p["beta"] >= 1 or p["alpha"] + gamma / 2 + p["beta"] > 1 + _PERSISTENCE_TOL:
            return f"not stationary (beta {p['beta']:.6g})"
        return None

    def _starts(self, v: float) -> list[list[float]]:
        """Fixed fallback starting points (no randomness), tried in order."""
        out = []
        for a, b in ((0.05, 0.90), (0.10, 0.80), (0.02, 0.50)):
            if self.vol == "egarch":
                out.append([(1 - b) * math.log(v), a, 0.0, b])
            else:
                out.append([v * (1 - a - b), a, *([0.01] * self.asym), b])
        return out

    def _step(self, p: Mapping[str, float], v: float, r: float) -> float:
        raise NotImplementedError

    def predict(self, params: Mapping[str, float], h: DailySeries) -> float:
        v = params["v0"]
        for r in h.ret:
            v = self._step(params, v, r)
        return v


class Garch11(_Arch):
    name = "garch11"

    def _step(self, p: Mapping[str, float], v: float, r: float) -> float:
        return p["omega"] + p["alpha"] * r * r + p["beta"] * v


class GjrGarch(_Arch):
    name = "gjr_garch"
    asym = 1

    def _step(self, p: Mapping[str, float], v: float, r: float) -> float:
        a = p["alpha"] + (p["gamma"] if r < 0 else 0.0)
        return p["omega"] + a * r * r + p["beta"] * v


class Egarch(_Arch):
    name = "egarch"
    vol = "egarch"
    asym = 1
    revision = 2  # 2: log-variance recursion with a hard clamp; unusable fits rejected

    @property
    def hyper(self) -> dict[str, float]:
        return {"log_span": _LOG_SPAN}

    def _problem(self, p: Mapping[str, float], s: DailySeries) -> str | None:
        """arch bounds neither alpha nor gamma and clamps its own recursion silently, so it
        can return huge values that explode here even with beta below 1. A usable fit
        therefore never touches the clamp on the very data it was fitted on."""
        if not all(math.isfinite(x) for x in p.values()):
            return "non-finite parameter"
        if abs(p["beta"]) >= 1 - _TOL:
            return f"not stationary (beta {p['beta']:.6g})"
        for day, (_, hit) in zip(s.days, self._path(p, s), strict=True):
            if hit:
                return (f"explodes on its own fit window at {day} "
                        f"(alpha {p['alpha']:.4g}, gamma {p['gamma']:.4g})")  # fmt: skip
        return None

    @staticmethod
    def _path(p: Mapping[str, float], h: DailySeries) -> Iterator[tuple[float, bool]]:
        """(log variance after each session, was it clamped)."""
        mid = x = math.log(p["v0"])
        for r in h.ret:
            z = r * math.exp(-x / 2)
            raw = p["omega"] + p["alpha"] * (abs(z) - _ABS_Z) + p["gamma"] * z + p["beta"] * x
            x = min(mid + _LOG_SPAN, max(mid - _LOG_SPAN, raw))
            yield x, x != raw

    def predict(self, params: Mapping[str, float], h: DailySeries) -> float:
        x, hit = math.log(params["v0"]), False
        for x, hit in self._path(params, h):  # noqa: B007 - the last pair is the forecast
            pass
        if hit:  # a clamped number is a failure to report, not a forecast
            raise FitError(f"egarch: the variance exploded on {h.days[-1]}")
        return math.exp(x)


class HarRv(Model):
    """Corsi (2009): OLS of next RV on the last day, week (5) and month (22) means.
    A forecast below the smallest RV of the fit window is raised to it. One linear step
    from observed values, no recursion, so nothing can compound or overflow."""

    name = "har_rv"
    kind: ClassVar[Kind] = "variance"
    min_fit = 250
    min_history = MONTH

    @staticmethod
    def _x(rv: Sequence[float]) -> list[float]:
        return [1.0, rv[-1], math.fsum(rv[-5:]) / 5, math.fsum(rv[-MONTH:]) / MONTH]

    def _fit(self, s: DailySeries) -> dict[str, float]:
        x = np.array([self._x(s.rv[i - MONTH : i]) for i in range(MONTH, len(s))])
        y = np.asarray(s.rv[MONTH:])
        try:
            b, _, rank, _ = np.linalg.lstsq(x, y, rcond=None)
        except np.linalg.LinAlgError as exc:
            raise FitError(f"har_rv: {exc}") from exc
        if rank < 4:
            raise FitError("har_rv: collinear regressors")
        return {"b0": b[0], "bd": b[1], "bw": b[2], "bm": b[3], "floor": min(s.rv)}

    def predict(self, params: Mapping[str, float], h: DailySeries) -> float:
        c = (params["b0"], params["bd"], params["bw"], params["bm"])
        return max(params["floor"], math.fsum(a * b for a, b in zip(c, self._x(h.rv), strict=True)))


class HarRvLog(Model):
    """Corsi's HAR on log RV: OLS of next log RV on the logs of the last day, week (5) and
    month (22) mean RV. exp() of a mean log is too low, so the forecast is
    exp(prediction + s2 / 2) with s2 the residual variance (exact for normal residuals).
    Always positive, no floor. DESIGNED AFTER SEEING har_rv FAIL (docs/DECISIONS.md)."""

    name = "har_rv_log"
    kind: ClassVar[Kind] = "variance"
    min_fit = 250
    min_history = MONTH

    @staticmethod
    def _x(rv: Sequence[float]) -> list[float]:
        return [1.0, math.log(rv[-1]), math.log(math.fsum(rv[-5:]) / 5),
                math.log(math.fsum(rv[-MONTH:]) / MONTH)]  # fmt: skip

    def _fit(self, s: DailySeries) -> dict[str, float]:
        x = np.array([self._x(s.rv[i - MONTH : i]) for i in range(MONTH, len(s))])
        y = np.log(np.asarray(s.rv[MONTH:]))
        try:
            b, _, rank, _ = np.linalg.lstsq(x, y, rcond=None)
        except np.linalg.LinAlgError as exc:
            raise FitError(f"har_rv_log: {exc}") from exc
        if rank < 4:
            raise FitError("har_rv_log: collinear regressors")
        s2 = float(np.sum((y - x @ b) ** 2)) / (len(y) - 4)
        return {"b0": b[0], "bd": b[1], "bw": b[2], "bm": b[3], "s2": s2}

    def predict(self, params: Mapping[str, float], h: DailySeries) -> float:
        c = (params["b0"], params["bd"], params["bw"], params["bm"])
        x = math.fsum(a * b for a, b in zip(c, self._x(h.rv), strict=True)) + params["s2"] / 2
        if abs(x) > 700:  # exp would overflow or vanish
            raise FitError(f"har_rv_log: log variance forecast {x:.4g}")
        return math.exp(x)
