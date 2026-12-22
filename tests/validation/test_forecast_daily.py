"""The daily pass: idempotent, calendar driven, and honest about what it did not do."""

from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import pytest
from tests.validation.forecast_world import CUT, DAYS, EARLY, SYMS, World, forecaster, past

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
from kestrel_validation.forecast_ledger import ForecastIntegrityError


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
    assert rep.resolved == [DAYS[1]]
    assert rep.missed == {"coin_flip": 1, "rolling_std": 0}  # still warming up
    w.at(DAYS[2], 25)
    assert _pass(w).issued == ["coin_flip"]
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
    reports = [{"steps": [{"challenger": "garch11", "passed": True},
                          {"challenger": "har_rv", "passed": False}]},
               {"steps": [{"challenger": "base_rate", "passed": True}]}]  # fmt: skip
    cuts, fs = freeze_all([past(s, 700) for s in SYMS], passed_models(reports), window=600)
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
