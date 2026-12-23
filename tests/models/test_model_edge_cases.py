"""Floors, zero returns, grid edges and probability bounds."""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import date, timedelta

import numpy as np
import pytest
from tests.models.sims import simulate

from kestrel_models import MODELS, DailySeries, FitError
from kestrel_models.forecaster import Calibration, FrozenForecaster, freeze

S = simulate(3, "gjr", 900)


def _flat(n: int, ret: list[float], symbol: str = "SIM") -> DailySeries:
    # later than S ends, so parameters fitted on S may be used on it
    days = tuple(date(2020, 1, 1) + timedelta(i) for i in range(n))
    return DailySeries(symbol, days, tuple(ret), (1.0,) * n)


def test_har_rv_is_floored_at_the_fit_windows_smallest_rv() -> None:
    """Catches a missing floor (negative variance) or one taken from the history
    being forecast instead of the frozen fit window."""
    m = MODELS["har_rv"]
    f = m.fit(S.slice(0, 700))
    low = f.model_copy(update={"params": {**f.params, "b0": -1e6}})
    calm = replace(S, rv=(*S.rv[:700], *(min(S.rv) / 100 for _ in S.rv[700:])))
    assert m.forecast(low, calm) == min(S.rv[:700])


def test_har_rv_refuses_collinear_regressors() -> None:
    """Catches an arbitrary least-squares solution on a stuck (constant) RV feed."""
    with pytest.raises(FitError, match="collinear"):
        MODELS["har_rv"].fit(_flat(300, [1.0] * 300))


def test_egarch_handles_a_zero_return() -> None:
    """Catches a sign/size term written as r/|r| or log(r^2): an unchanged close is a
    normal day, with z = 0."""
    m = MODELS["egarch"]
    f = m.fit(S.slice(0, 700))
    h = S.slice(0, 800)
    zero = replace(h, ret=(*h.ret[:-1], 0.0))
    v = m.forecast(f, h.slice(0, 799))
    p = f.params
    want = math.exp(p["omega"] - p["alpha"] * math.sqrt(2 / math.pi) + p["beta"] * math.log(v))
    assert m.forecast(f, zero) == pytest.approx(want, rel=1e-12)


def test_momentum_on_a_flat_window_is_its_intercept() -> None:
    """Catches a division by zero when all 20 returns are exactly zero."""
    m = MODELS["momentum"]
    f = m.fit(S.slice(0, 700))
    flat = replace(S, ret=(*S.ret[:-20], *([0.0] * 20)))
    assert m.forecast(f, flat) == pytest.approx(1 / (1 + math.exp(-f.params["a"])))


@pytest.mark.parametrize(("ret", "want"), [(1.0, 0.99), (-1.0, 0.01), (0.0, 0.01)])
def test_a_model_probability_is_clipped(ret: float, want: float) -> None:
    """Catches p = 0 or 1 (infinite log loss), and a zero return counted as up."""
    m = MODELS["base_rate"]
    s = _flat(300, [ret] * 300)
    assert m.forecast(m.fit(s), s) == want


def _on_grid(rv_ratio: list[float], cut: float, abs_z: list[float]) -> FrozenForecaster:
    base = freeze(
        "rolling_std", "rolling_std", ["vol_high", "inside_1", "inside_165"], [S], {"SIM": 1.0}
    )
    grid = Calibration(abs_z=tuple(abs_z), rv_ratio=tuple(rv_ratio))
    return base.model_copy(update={"calibration": {"SIM": grid}, "vol_cut": {"SIM": cut}})


@pytest.mark.parametrize(
    ("cut", "want"),
    [
        (0.5, 0.99),  # below the grid: certain, so clipped
        (1.0, 0.99),  # exactly the smallest point
        (11.0, 0.75),  # exactly an inner point
        (11.5, 0.7375),  # halfway between two
        (41.0, 0.01),  # exactly the largest point
        (100.0, 0.01),  # above the grid
    ],
)
def test_calibration_grid_edges(cut: float, want: float) -> None:
    """Catches an off-by-one or index error at the ends of the quantile grid, a lost
    interpolation, and unclipped probabilities."""
    h = _flat(30, [1.0, -1.0] * 15)  # rolling variance is exactly 1
    f = _on_grid([float(k) for k in range(1, 42)], cut, [float(k) for k in range(41)])
    assert f.forecast(h)["vol_high"] == pytest.approx(want, abs=1e-12)


def test_calibration_grid_with_tied_points() -> None:
    """Zero returns make equal quantiles: no division by zero, and a value on a tie
    takes the whole tie's share."""
    h = _flat(30, [1.0, -1.0] * 15)
    tied = [1.0] * 21 + [float(k) for k in range(2, 22)]  # half the sample is <= 1
    f = _on_grid([float(k) for k in range(1, 42)], 11.0, tied)
    got = f.forecast(h)
    assert got["inside_1"] == 0.5
    assert got["inside_165"] == pytest.approx((20 + 0.65) / 40)


def _log_har(seed: int, n: int) -> tuple[DailySeries, list[float]]:
    """Log RV that follows a HAR exactly, and the true E[RV | past] of each day."""
    r = np.random.default_rng(seed)
    rv, mean = [1.0] * 22, [1.0] * 22
    for _ in range(n - 22):
        x = 0.35 * math.log(rv[-1]) + 0.35 * math.log(sum(rv[-5:]) / 5)
        x += 0.2 * math.log(sum(rv[-22:]) / 22)
        mean.append(math.exp(x + 0.5**2 / 2))
        rv.append(math.exp(x + 0.5 * float(r.standard_normal())))
    days = tuple(date(2010, 1, 1) + timedelta(i) for i in range(n))
    return DailySeries("SIM", days, (0.1,) * n, tuple(rv)), mean


def test_har_rv_log_recovers_the_true_conditional_mean() -> None:
    """Catches a missing or doubled bias correction (off by 13% here)."""
    m = MODELS["har_rv_log"]
    s, mean = _log_har(5, 6000)
    f = m.fit(s.slice(0, 5000))
    assert f.params["s2"] == pytest.approx(0.25, rel=0.06)
    ratio = [m.forecast(f, s.slice(i - 30, i)) / mean[i] for i in range(5000, 6000)]
    assert np.mean(ratio) == pytest.approx(1.0, abs=0.03)
    assert np.std(ratio) < 0.05


def test_har_rv_log_stays_sane_after_a_crash_where_har_rv_hits_its_floor() -> None:
    """The March 2020 case: a crash inside the fit window, then falling volatility."""
    s, _ = _log_har(6, 1100)
    crash = [40.0, 90.0, 60.0, 150.0, 80.0, 50.0, 70.0, 30.0, 25.0, 20.0]
    after = [12.0, 9.0, 8.0, 6.0, 5.0, 5.0, 4.0, 4.0, 3.0, 3.0]
    s = replace(s, rv=(*s.rv[:990], *crash, *after, *s.rv[1010:]))
    old, new = (MODELS[k] for k in ("har_rv", "har_rv_log"))
    fo, fn = old.fit(s.slice(0, 1000)), new.fit(s.slice(0, 1000))
    days = range(1001, 1021)
    floored = [i for i in days if old.forecast(fo, s.slice(i - 30, i)) == fo.params["floor"]]
    assert floored
    for i in days:
        v = new.forecast(fn, s.slice(i - 30, i))
        assert 0.2 < v / s.rv[i - 1] < 20


def test_har_rv_log_refuses_what_it_cannot_fit() -> None:
    m = MODELS["har_rv_log"]
    with pytest.raises(FitError, match="collinear"):
        m.fit(_flat(300, [1.0] * 300))
    f = m.fit(S.slice(0, 700))
    wild = f.model_copy(update={"params": {**f.params, "b0": 1e4}})
    with pytest.raises(FitError, match="log variance"):
        m.forecast(wild, S)
