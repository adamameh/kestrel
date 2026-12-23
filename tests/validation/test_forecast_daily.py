"""The daily pass: idempotent, calendar driven, and honest about what it did not do."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.validation.forecast_world import CUT, DAYS, EARLY, SYMS, World, forecaster, past
from tests.validation.ladder_world import cutoffs

from kestrel_models.base import DailySeries, FitError
from kestrel_models.forecaster import BANDS, FrozenForecaster, Target
from kestrel_validation.forecast_daily import DailyReport, run_daily
from kestrel_validation.forecast_freeze import (
    freeze_all,
    load_cuts,
    load_forecasters,
    passed_models,
    write_frozen,
)
from kestrel_validation.forecast_intake import decide_forecast
from kestrel_validation.forecast_ledger import (
    ExclusionRequest,
    ForecastIntegrityError,
    ForecastRefused,
    load_exclusions,
)
from kestrel_validation.forecast_scorer import score


@pytest.fixture
def w() -> World:
    w = World()
    w.ledger.register(actor="t", forecaster=forecaster("coin_flip", "coin_flip", "up"))
    w.ledger.register(actor="t", forecaster=forecaster("rolling_std", "rolling_std", "rv"))
    return w


def _pass(w: World) -> DailyReport:
    return run_daily(ledger=w.ledger, calendar=w.cal, inputs=w.inputs, clock=w.clock.now,
                     send=lambda raw: decide_forecast(raw, w.ledger), first=DAYS[0])  # fmt: skip


def test_waits_for_data_then_issues_once(w: World) -> None:
    w.at(DAYS[0], 19)
    assert _pass(w).session is None
    w.at(DAYS[0], 20)
    rep = _pass(w)
    assert (rep.issued, rep.waiting) == (["coin_flip"], {"rolling_std": "1 of 20 sessions"})
    w.at(DAYS[0], 30)
    assert _pass(w).issued == []
    assert len(w.ledger.batches()) == 1


def test_early_close_and_holiday(w: World) -> None:
    w.at(EARLY, 21)  # 13:21 in New York
    assert "coin_flip" in _pass(w).issued
    w.clock.set(w.close(EARLY) + timedelta(days=1))  # Saturday
    rep = _pass(w)
    assert (rep.session, rep.issued) == (None, [])


def test_a_missed_day_is_counted_and_never_backfilled(w: World) -> None:
    w.at(DAYS[0], 25)
    _pass(w)
    w.at(DAYS[1], 61)  # one minute after the lock
    rep = _pass(w)
    assert (rep.session, rep.issued) == (None, [])
    assert rep.resolved == []  # final only once the next session has closed
    assert rep.missed == {"coin_flip": 1, "rolling_std": 0}  # still warming up
    w.at(DAYS[2], 25)
    rep = _pass(w)
    assert (rep.issued, rep.resolved) == (["coin_flip"], [DAYS[1]])
    assert [b.data_session for b in w.ledger.batches()] == [DAYS[0], DAYS[2]]


def test_bad_data_produces_no_forecast(w: World) -> None:
    w.broken.add(DAYS[0])
    w.at(DAYS[0], 25)
    rep = _pass(w)
    assert rep.issued == []
    assert rep.problem is not None
    w.broken.clear()
    assert _pass(w).issued == ["coin_flip"]  # recovered inside the window


def test_one_failing_model_does_not_cost_the_others(
    w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    w.ledger.register(actor="t", forecaster=forecaster("base_rate", "base_rate", "up"))
    w.at(DAYS[0], 25)
    real = FrozenForecaster.forecast

    def flaky(self: FrozenForecaster, h: DailySeries) -> dict[Target, float]:
        if self.forecaster_id == "coin_flip":
            raise FitError("boom")
        return real(self, h)

    monkeypatch.setattr(FrozenForecaster, "forecast", flaky)
    rep = _pass(w)
    assert rep.issued == ["base_rate"]
    assert "boom" in rep.refused["coin_flip"]


def test_freeze_takes_references_and_ladder_winners_only(tmp_path: Path) -> None:
    (tmp_path / "governance").mkdir()
    cut = cutoffs(1000, 21, 2377, 4, t_05=2.4, t_025=2.8)

    def report(*steps: dict[str, Any]) -> dict[str, Any]:
        return {"cutoffs": cut.sha256(), "steps": list(steps)}

    def step(small: str, big: str, t: float, *, passed: bool, **kw: Any) -> Any:
        r = {"test": "diebold_mariano", "n": 1377, "mean": 0.1, "t": t, "p": 0.01, **kw}
        return {"incumbent": small, "challenger": big, "passed": passed, "decided_by": r}

    reports = [report(step("rolling_std", "garch11", 2.3, passed=True),
                      step("garch11", "har_rv", 0.1, passed=False)),
               report(step("coin_flip", "base_rate", 2.5, passed=True))]  # fmt: skip
    # t = 2.3 has p about 0.01 but is under the calibrated 2.4: it may not enter.
    weak = report(step("garch11", "gjr_garch", 2.3, passed=True))
    with pytest.raises(ForecastIntegrityError, match="calibrated cutoff"):
        passed_models([weak], cut)
    for bad, why in (({"test": "clark_west"}, "another test"), ({"mean": -0.1}, "no lower mean")):
        with pytest.raises(ForecastIntegrityError, match=why):
            passed_models([report(step("garch11", "gjr_garch", 9.0, passed=True, **bad))], cut)
    with pytest.raises(ForecastIntegrityError, match="calibrated cutoff"):
        passed_models([report(step("garch11", "har_rv", 9.0, passed=True, p=0.06))], cut)
    others: list[dict[str, Any]] = [{"steps": []}, {"cutoffs": "0" * 64, "steps": []}]
    for other in others:
        with pytest.raises(ForecastIntegrityError, match="other pass cutoffs"):
            passed_models([other], cut)
    cuts, fs = freeze_all([past(s, 700) for s in SYMS], passed_models(reports, cut), window=600)
    ids = {"base_rate", "coin_flip", "garch11", "h001_band", "rolling_std"}
    assert {f.forecaster_id for f in fs} == ids
    assert all(x.fit_through == date(2025, 6, 17) for f in fs for x in f.fits.values())
    write_frozen(cuts, fs, tmp_path)
    assert load_cuts(tmp_path) == cuts
    assert {f.version for f in load_forecasters(tmp_path)} == {f.version for f in fs}
    with pytest.raises(ForecastIntegrityError, match="new version"):
        write_frozen(cuts, fs, tmp_path)
    with pytest.raises(ForecastIntegrityError):
        load_cuts(tmp_path / "none")


def test_band_forecast_matches_its_calibration_sample() -> None:
    """The band reference's probability is how often the fit window stayed inside."""
    f = forecaster("h001_band", "rolling_std", "inside_1", "inside_165")
    h = past(SYMS[0])
    z = f.calibration[SYMS[0]].abs_z
    got = f.forecast(h)
    for t, k in BANDS.items():
        share = sum(x <= k for x in z) / len(z)
        assert got[t] == pytest.approx(share, abs=0.03)
    assert CUT  # the world's cut is unused by a band forecaster


def test_an_excluded_session_counts_as_missing_and_the_lane_goes_on(w: World) -> None:
    ask = [ExclusionRequest(symbol=s, session=DAYS[3], approved_by="adam", approved_on=DAYS[4])
           for s in SYMS]  # fmt: skip
    for d in DAYS[:3]:
        w.at(d, 25)
        _pass(w)
    w.broken.add(DAYS[3])
    w.at(DAYS[3], 25)
    rep = run_daily(ledger=w.ledger, calendar=w.cal, inputs=w.inputs, clock=w.clock.now,
                    send=lambda raw: decide_forecast(raw, w.ledger), first=DAYS[0],
                    exclusions=ask)  # fmt: skip
    assert "too early" in rep.refused[f"exclusion of AAA {DAYS[3]}"]
    w.at(DAYS[4], 25)
    rep = run_daily(ledger=w.ledger, calendar=w.cal, inputs=w.inputs, clock=w.clock.now,
                    send=lambda raw: decide_forecast(raw, w.ledger), first=DAYS[0],
                    exclusions=ask)  # fmt: skip
    assert rep.refused == {}
    assert rep.issued == []  # DAYS[4]'s return would start from the broken close
    x = w.ledger.exclusions()[0]
    assert (x.approved_by, x.fault) == ("adam", "0 of 390 minutes present")
    w.at(DAYS[5], 25)
    assert _pass(w).issued == ["coin_flip"]  # without the exclusion it never could again
    w.at(DAYS[7], 25)
    _pass(w)
    s = next(s for s in score(w.ledger) if s.forecaster_id == "coin_flip")
    assert (s.excluded, s.unresolved) == (1, 1)  # unresolved: the one just issued
    assert DAYS[3] in {b.target_session for b in w.ledger.batches()}  # still on the record
    assert DAYS[3] not in w.ledger.resolutions()


def test_exclusion_rules(w: World) -> None:
    def ask(day: date) -> ExclusionRequest:
        return ExclusionRequest(symbol="AAA", session=day, approved_by="adam", approved_on=day)

    for d in DAYS[:3]:
        w.at(d, 25)
        _pass(w)
    with pytest.raises(ForecastRefused, match="no data fault"):
        w.ledger.exclude(actor="t", request=ask(DAYS[0]))  # a bad forecast is not a fault
    w.broken.add(DAYS[1])  # breaks AFTER it was scored
    assert DAYS[1] in w.ledger.resolutions()
    with pytest.raises(ForecastRefused, match="already scored"):
        w.ledger.exclude(actor="t", request=ask(DAYS[1]))
    w.broken = {DAYS[2]}
    w.at(DAYS[3], 5)
    w.ledger.exclude(actor="t", request=ask(DAYS[2]))
    with pytest.raises(ForecastRefused, match="already excluded"):
        w.ledger.exclude(actor="t", request=ask(DAYS[2]))
    # Only AAA is excluded: BBB's forecast for the day still counts once its data is back.
    w.broken.clear()
    _pass(w)
    assert set(w.ledger.resolutions()[DAYS[2]].outcomes) == {"BBB"}


def test_no_forecaster_joins_after_forecasting_started_without_a_new_plan(w: World) -> None:
    w.at(DAYS[0], 25)
    _pass(w)
    late = forecaster("base_rate", "base_rate", "up")
    with pytest.raises(ForecastRefused, match="new owner-approved alpha plan"):
        w.ledger.register(actor="t", forecaster=late)
    w.ledger.plan = w.ledger.plan.model_copy(update={"added_versions": (late.version,)})
    w.ledger.register(actor="t", forecaster=late)


def test_the_exclusion_list_is_the_owners(tmp_path: Path) -> None:
    assert load_exclusions() == ()
    with pytest.raises(ForecastIntegrityError):
        load_exclusions(tmp_path / "none.json")
    p = tmp_path / "x.json"
    p.write_text('{"rule": "r", "exclusions": [{"symbol": "QQQ", "session": "2027-01-05"}]}')
    with pytest.raises(ForecastIntegrityError, match="approved_by"):
        load_exclusions(p)
