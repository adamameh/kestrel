"""A model that blows up is a counted failure; it never stops or silently passes the ladder."""

from __future__ import annotations

import contextlib
import json
import math
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.models.sims import simulate
from tests.validation.ladder_world import cutoffs

from kestrel_core.adjust import ActionKind, CorporateAction
from kestrel_core.bars import Bar
from kestrel_models import MODELS, DailySeries, FitError
from kestrel_models.volatility import _ABS_Z, Egarch, Ewma, Garch11, GjrGarch
from kestrel_validation import ladder, ladder_diagnose
from kestrel_validation.ladder import run_ladder, walk

W, REFIT = 750, 50


def _shock(s: DailySeries, at: int, ret: float) -> DailySeries:
    return replace(s, ret=(*s.ret[:at], ret, *s.ret[at + 1 :]))


# -------------------------------------------------------------------- the models
@pytest.mark.parametrize("at", [300, 900, 998, 1100])
@pytest.mark.parametrize("ret", [-40.0, -70.0, -300.0, 1e6])
@pytest.mark.parametrize("name", ["egarch", "garch11", "gjr_garch", "har_rv", "har_rv_log"])
def test_an_extreme_shock_gives_a_forecast_or_a_fit_error(name: str, ret: float, at: int) -> None:
    """Regression: the first real ladder run died in EGARCH's exp()."""
    m, s = MODELS[name], _shock(simulate(3, "gjr", 1150), at, ret)
    try:
        f = m.fit(s.slice(0, 1000))
    except FitError:
        return
    for i in range(1000, 1150, 25):
        with contextlib.suppress(FitError):
            assert 0 < m.forecast(f, s.slice(i - 1000, i)) < float("inf")


# Hand-chosen, never fitted: what an optimizer returns on a degenerate fit depends on the
# platform (alpha was about -43,982 on a Mac and -284 on Linux x86 for the same series).
DEGENERATE = {"omega": 0.0, "alpha": -40_000.0, "gamma": 20_000.0, "beta": 0.5, "v0": 1.0}


def _solutions(monkeypatch: pytest.MonkeyPatch, params: dict[str, float]) -> None:
    """The optimizer "returns" exactly these parameters, from every fit window."""
    monkeypatch.setattr(Egarch, "solutions", lambda *_: iter([dict(params)]))


def test_the_old_arithmetic_overflows_on_degenerate_parameters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    p = DEGENERATE
    s = _shock(_shock(simulate(3, "gjr", 1050), 900, -70.0), 0, 0.1)  # z = 0.1 on day one
    _solutions(monkeypatch, p)
    o = ladder_diagnose.find_overflow(s, 1000, 21)
    assert o is not None
    assert (o.symbol, o.forecast_for, o.largest) == ("SIM", s.days[1000], s.days[900])
    assert o.params == p
    assert (o.session, o.z, o.log_var) == (s.days[0], 0.1, 0.0)
    assert "counts a failed refit" in o.now
    with pytest.raises(OverflowError):  # a real overflow, not a variance that fell to zero
        math.exp(p["omega"] + p["alpha"] * (abs(o.z) - _ABS_Z) + p["gamma"] * o.z
                 + p["beta"] * o.log_var)  # fmt: skip


def test_the_beta_rule_alone_does_not_catch_degenerate_parameters() -> None:
    m, s = Egarch(), simulate(3, "gjr", 1000)
    assert abs(DEGENERATE["beta"]) < 1
    # Same omega, beta and v0 with ordinary alpha and gamma: nothing wrong.
    assert m._problem({**DEGENERATE, "alpha": 0.05, "gamma": -0.02}, s) is None
    assert "explodes on its own fit window" in (m._problem(DEGENERATE, s) or "")


def test_the_model_clamps_degenerate_parameters_and_fails_the_refit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    m, s = Egarch(), simulate(3, "gjr", 1000)
    path = list(m._path(DEGENERATE, s))
    assert len(path) == len(s)
    assert any(hit for _, hit in path)
    assert all(abs(x - math.log(DEGENERATE["v0"])) <= m.hyper["log_span"] for x, _ in path)
    _solutions(monkeypatch, DEGENERATE)
    with pytest.raises(FitError, match="explodes on its own fit window"):
        m.fit(s)


def test_the_ladder_goes_on_past_a_degenerate_egarch(monkeypatch: pytest.MonkeyPatch) -> None:
    _solutions(monkeypatch, DEGENERATE)
    s = _series(1000)
    rep = run_ladder((("rolling_std",), ("egarch",), ("ewma",)), s, window=W, refit=REFIT,
                     cutoffs=cutoffs(W, REFIT, 1000, 4))  # fmt: skip
    egarch, ewma = rep.steps
    assert (egarch.challenger, egarch.passed, egarch.decided_by) == ("egarch", False, None)
    assert (ewma.incumbent, ewma.challenger) == ("rolling_std", "ewma")
    assert ewma.decided_by is not None
    refits = [f for f in rep.failures if f.stage == "refit"]
    assert len(refits) == 4 * 5  # every refit of every symbol is counted
    assert all(f.model == "egarch" and "explodes" in f.reason for f in refits)


def _assert_handled(s: DailySeries) -> None:
    """Accepted parameters never touch the clamp on their own window; rejected ones are
    counted. Either way there is one usable forecast per session."""
    m = Egarch()
    for p in m.solutions(s.slice(0, 1000)):
        if m._problem(p, s.slice(0, 1000)) is None:
            assert not any(hit for _, hit in m._path(p, s.slice(0, 1000)))
    w = walk("egarch", s, 1000, 21)
    assert len(w.forecasts) == len(s) - 1000
    assert all(0 < f < float("inf") for f in w.forecasts)
    assert w.failed_refits == sum(f.stage == "refit" for f in w.failures)
    ladder_diagnose.find_overflow(s, 1000, 21)  # may or may not find one; never raises


def test_a_real_fit_on_a_pathological_series_is_handled_whatever_it_returns() -> None:
    """Nothing here may depend on the optimizer's numbers: they differ by platform."""
    _assert_handled(_shock(simulate(3, "gjr", 1050), 900, -70.0))
    assert ladder_diagnose.find_overflow(simulate(3, "gjr", 1050), 1000, 21) is None


@pytest.mark.parametrize("alpha", [-1e300, -43_982.0, -284.14, -1.0, 0.0, 0.05, 5.0, 1e300,
                                   float("inf"), float("nan")])  # fmt: skip
def test_any_alpha_the_optimizer_could_return_is_handled(
    alpha: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    _solutions(monkeypatch, {**OK, "alpha": alpha})
    _assert_handled(_shock(simulate(3, "gjr", 1050), 900, -70.0))


OK = {"omega": 0.01, "alpha": 0.05, "gamma": 0.02, "beta": 0.9, "v0": 1.0}


@pytest.mark.parametrize(
    ("model", "change", "why"),
    [
        (Egarch(), {"beta": 1.0}, "not stationary"),
        (Egarch(), {"beta": -1.2}, "not stationary"),
        (Egarch(), {"alpha": -4e4}, "explodes on its own fit window"),
        (Egarch(), {"gamma": float("nan")}, "non-finite"),
        (GjrGarch(), {"beta": 1.0, "alpha": 0.0, "gamma": 0.0}, "not stationary"),
        (GjrGarch(), {"alpha": 0.2}, "not stationary"),
        (GjrGarch(), {"gamma": -0.2}, "negative"),
        (Garch11(), {"alpha": -0.1}, "negative"),
    ],
)
def test_unusable_parameters_are_rejected_at_fit(
    model: Egarch | Garch11 | GjrGarch, change: dict[str, float], why: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    s = simulate(1, "garch", 600)
    good = {k: v for k, v in OK.items() if k != "gamma" or model.asym}
    assert model._problem(good, s) is None
    monkeypatch.setattr(type(model), "solutions", lambda *_: iter([{**good, **change}]))
    with pytest.raises(FitError, match=why):
        model.fit(s)
    monkeypatch.setattr(type(model), "solutions", lambda *_: iter([{**good, **change}, good]))
    assert model.fit(s).params == good  # the next start is tried first


def test_a_clamped_egarch_forecast_is_an_error_and_later_ones_recover() -> None:
    m, s = Egarch(), simulate(2, "garch", 900)
    f = m.fit(s.slice(0, 700))
    f = f.model_copy(update={"params": {**f.params, "alpha": 0.3}})
    hit = _shock(s, 800, -200.0)
    with pytest.raises(FitError, match=f"exploded on {s.days[800]}"):
        m.forecast(f, hit.slice(0, 801))
    assert m.forecast(f, hit.slice(0, 802)) > 0


# -------------------------------------------------------------------- the ladder
def _series(n: int = 1500) -> list[DailySeries]:
    return [simulate(10 + i, "garch", n, f"S{i}") for i in range(4)]


def _break(monkeypatch: pytest.MonkeyPatch, what: str, bad: set[date], exc: Exception) -> None:
    """GARCH becomes a cheap EWMA that raises for S1 when the last seen day is in ``bad``."""

    def fit(_: Any, s: DailySeries) -> dict[str, float]:
        if what == "fit" and s.symbol == "S1" and s.days[-1] in bad:
            raise exc
        return {"x": 1.0}

    def predict(_: Any, __: Mapping[str, float], h: DailySeries) -> float:
        if what == "forecast" and h.symbol == "S1" and h.days[-1] in bad:
            raise exc
        return Ewma().predict({}, h)

    monkeypatch.setattr(Garch11, "_fit", fit)
    monkeypatch.setattr(Garch11, "predict", predict)


def _ladder(series: list[DailySeries], **kw: Any) -> ladder.LadderReport:
    cut = cutoffs(W, REFIT, len(series[0]), 4)
    return run_ladder((("rolling_std",), ("garch11",), ("har_rv",)), series, window=W,
                      refit=REFIT, cutoffs=cut, **kw)  # fmt: skip


def test_a_few_failures_are_listed_and_the_ladder_goes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    s = _series()
    day = s[1].days[W + 6]
    _break(monkeypatch, "forecast", {day}, OverflowError("math range error"))
    rep = _ladder(s)
    (f,) = rep.failures
    assert (f.model, f.symbol, f.day, f.stage) == ("garch11", "S1", s[1].days[W + 7], "forecast")
    assert f.reason == "OverflowError: math range error"
    assert all(st.decided_by is not None for st in rep.steps)
    w = walk("garch11", s[1], W, REFIT)
    assert w.forecasts[7] == w.forecasts[6]  # its own last good forecast, scored as is
    assert rep.to_json()["failures"][0]["day"] == f.day.isoformat()


@pytest.mark.parametrize("what", ["fit", "forecast"])
def test_too_many_failures_fail_only_that_step(monkeypatch: pytest.MonkeyPatch, what: str) -> None:
    """1 of 15 refits is over 5%; 8 of 750 forecasts is over 1%. One symbol is enough."""
    s = _series()
    bad = {s[1].days[W - 1]} if what == "fit" else set(s[1].days[W + 20 : W + 28])
    _break(monkeypatch, what, bad, FitError("boom"))
    rep = _ladder(s)
    garch, har = rep.steps
    assert (garch.passed, garch.decided_by) == (False, None)
    assert "S1: " in garch.note
    assert (har.incumbent, har.challenger) == ("rolling_std", "har_rv")
    assert har.decided_by is not None
    if what == "fit":  # no parameters until the second refit: every session is counted
        assert sum(f.stage == "forecast" for f in rep.failures) == REFIT


def test_finished_walks_survive_a_crash_and_are_reused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    s = _series(1000)
    rungs = (("rolling_std",), ("ewma",))
    cut, saved = cutoffs(W, REFIT, 1000, 4), tmp_path / "saved"

    def go() -> ladder.LadderReport:
        return run_ladder(rungs, s, window=W, refit=REFIT, cutoffs=cut, checkpoints=saved,
                          progress=True)  # fmt: skip

    real = ladder.walk

    def dies(name: str, one: DailySeries, window: int, refit: int) -> ladder.Walk:
        if (name, one.symbol) == ("ewma", "S2"):
            raise MemoryError
        return real(name, one, window, refit)

    monkeypatch.setattr(ladder, "walk", dies)
    with pytest.raises(MemoryError):
        go()
    assert len(list(saved.glob("*.json"))) == 6
    ran: list[str] = []

    def counts(name: str, one: DailySeries, window: int, refit: int) -> ladder.Walk:
        ran.append(f"{name} {one.symbol}")
        return real(name, one, window, refit)

    monkeypatch.setattr(ladder, "walk", counts)
    capsys.readouterr()
    rep = go()
    assert ran == ["ewma S2", "ewma S3"]
    out = capsys.readouterr().out
    assert "[1/8] rolling_std S0: 250 forecasts, failed 0/5 refits, 0 forecasts, from" in out
    monkeypatch.setattr(ladder, "walk", real)
    assert rep == run_ladder(rungs, s, window=W, refit=REFIT, cutoffs=cut)


def test_a_stale_or_damaged_checkpoint_is_never_used(tmp_path: Path) -> None:
    s = _series(800)[0]
    p = ladder._checkpoint(tmp_path, "ewma", s, W, REFIT)
    others = [("ewma", s, W, 49), ("ewma", s, 700, REFIT), ("rolling_std", s, W, REFIT),
              ("ewma", _shock(s, 5, 1.0), W, REFIT)]  # fmt: skip
    assert p not in [ladder._checkpoint(tmp_path, *o) for o in others]
    w = replace(walk("ewma", s, W, REFIT), failures=(
        ladder.Failure("ewma", "S0", s.days[W], "forecast", "x"),))  # fmt: skip
    ladder._write_walk(p, w)
    assert ladder._read_walk(p) == w
    d = json.loads(p.read_text())
    d["walk"]["forecasts"][0] = 9.0
    p.write_text(json.dumps(d))
    assert ladder._read_walk(p) is None
    p.write_text(p.read_text()[:50])
    assert ladder._read_walk(p) is None


# ---------------------------------------------------------------- the diagnostic
def _facts(ret: float, rv: float, closes: list[str], acts: list[CorporateAction]) -> Any:
    d = date(2020, 3, 2)
    s = DailySeries("QQQ", (d,), (ret,), (rv,))
    t0 = datetime(2020, 3, 2, 14, 30, tzinfo=UTC)
    bars = [Bar("QQQ", t0 + timedelta(minutes=i), 1, Decimal(c), Decimal(c),
                Decimal(c), Decimal(c), 100, 5) for i, c in enumerate(closes)]  # fmt: skip
    return ladder_diagnose.session_facts(s, d, bars, acts)


def test_the_diagnostic_tells_a_data_fault_from_a_market_move() -> None:
    split, bad = _facts(-69.0, 4800.0, ["50", "50.1"], [])
    assert bad
    assert "unadjusted 2:1 split" in split[-1]
    tick, bad = _facts(0.1, 200.0, ["100", "110", "100.1"], [])
    assert bad
    assert "bad bar" in tick[-1]
    act = CorporateAction("QQQ", date(2020, 3, 3), ActionKind.DIVIDEND, cash=Decimal("0.5"))
    crash, bad = _facts(-12.0, 160.0, ["100", "99", "98"], [act])
    assert not bad
    assert "2020-03-03 0.5" in crash[1]


def test_the_diagnostic_prints_where_and_why(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    s = _shock(simulate(3, "gjr", 1022), 900, -70.0)

    def bars(_: Path, symbol: str, __: date, end: date) -> list[Bar]:
        t0 = datetime(end.year, end.month, end.day, 15, 0, tzinfo=UTC)
        p = Decimal(50)
        return [Bar(symbol, t0 + timedelta(minutes=i), 1, p, p, p, p, 100, 5)
                for i in range(3)]  # fmt: skip

    monkeypatch.setattr(ladder, "refuse_sealed_rows", lambda: None)
    monkeypatch.setattr(ladder, "load_daily", lambda *_: s)
    monkeypatch.setattr(ladder_diagnose, "load_bars", bars)
    monkeypatch.setattr(ladder_diagnose, "load_actions", lambda *_: [])
    with monkeypatch.context() as mp:
        _solutions(mp, DEGENERATE)
        out = ladder_diagnose._one(("QQQ", tmp_path))
    for want in ("QQQ: first overflow at session", "z=", "alpha=", f"{s.days[900]}: return -70.00%",
                 "unadjusted 2:1 split", "READING: DATA FAULT POSSIBLE"):  # fmt: skip
        assert want in out
    monkeypatch.setattr(ladder, "load_daily", lambda *_: simulate(3, "gjr", 1022))
    assert ladder_diagnose._one(("QQQ", tmp_path)) == "QQQ: no overflow in 22 forecasts"
    assert capsys.readouterr().out == ""
