"""Known answers for the model ladder (owner's test list, plan items 7, 8 and 17)."""

from __future__ import annotations

from dataclasses import replace

import pytest
from tests.models.sims import simulate
from tests.validation.ladder_world import cutoffs

from kestrel_models import DailySeries, FitError
from kestrel_validation.ladder import DIRECTION, LadderReport, run_ladder, walk

W, REFIT = 750, 50


def _four(dgp: str, seed: int, n: int = 1500) -> list[DailySeries]:
    return [simulate(seed + i, dgp, n, f"S{i}") for i in range(4)]


def _run(rungs: tuple[tuple[str, ...], ...], series: list[DailySeries]) -> LadderReport:
    cut = cutoffs(W, REFIT, len(series[0]), len(series))
    return run_ladder(rungs, series, window=W, refit=REFIT, cutoffs=cut)


def test_walk_never_sees_the_session_it_forecasts() -> None:
    s = simulate(1, "garch", 800)
    t = 780
    spiked = replace(s, ret=(*s.ret[:t], *(50.0 for _ in s.ret[t:])))
    a, b = walk("garch11", s, W, REFIT), walk("garch11", spiked, W, REFIT)
    k = t - W
    assert a.forecasts[: k + 1] == b.forecasts[: k + 1]  # t's own forecast included
    assert a.forecasts[k + 1] != b.forecasts[k + 1]


def test_garch_beats_rolling_std_on_a_garch_series() -> None:
    rep = _run((("rolling_std",), ("garch11",)), _four("garch", 10))
    assert rep.survivor == "garch11"
    assert rep.steps[0].decided_by is not None
    assert rep.steps[0].decided_by.test == "diebold_mariano"  # not nested


def test_garch_adds_nothing_on_a_constant_volatility_series() -> None:
    """Against a constant variance. Against a 20-day rolling std GARCH wins even
    here, correctly: 20 days is a noisy estimate of a constant (next test)."""
    rep = _run((("constant_var",), ("garch11",)), _four("constant", 20))
    assert rep.survivor == "constant_var"


def test_rolling_std_loses_to_garch_even_at_constant_volatility() -> None:
    rep = _run((("rolling_std",), ("garch11",)), _four("constant", 20))
    assert rep.survivor == "garch11"
    assert rep.losses["garch11"]["qlike"] < rep.losses["rolling_std"]["qlike"]


def test_direction_noise_passes_at_about_the_nominal_rate() -> None:
    """One seed proves nothing for a 5% test. At a true 5%, more than 6 passes in 40
    independent pools has probability under 1%."""
    passes = {"base_rate": 0, "momentum": 0}
    for k in range(40):
        for st in _run(DIRECTION, _four("constant", 1000 + 10 * k)).steps:
            passes[st.challenger] += st.passed
    assert max(passes.values()) <= 6, passes


def test_a_planted_trend_is_found_through_clark_west() -> None:
    rep = _run(DIRECTION, _four("trend", 40))
    assert rep.survivor == "momentum"
    assert {s.decided_by.test for s in rep.steps if s.decided_by} == {"clark_west"}


def test_symbols_must_share_sessions() -> None:
    a, b = simulate(1, "constant", 800, "A"), simulate(2, "constant", 801, "B")
    with pytest.raises(FitError, match="same sessions"):
        _run(DIRECTION, [a, b.slice(1, 801)])
