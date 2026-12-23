"""Void days: forecasts for a day the exchange never opened (owner, 2026-12-23)."""

from __future__ import annotations

from datetime import date

import pytest
from tests.validation.forecast_world import DAYS, World, forecaster

from kestrel_validation.forecast_daily import missed_sessions, record_missed, void_closed_days
from kestrel_validation.forecast_ledger import (
    CheckpointRun,
    ForecastEntry,
    ForecastRefused,
    Missed,
    Resolution,
    Void,
)
from kestrel_validation.forecast_scorer import (
    checkpoints,
    outcome_of,
    record_checkpoints,
    resolve_due,
    score,
)

IDS = ("coin_flip", "base_rate")


def _world(sessions: int, *, closed: date | None = None) -> World:
    """Both references forecast after each of the first ``sessions`` days that opened."""
    w = World()
    for fid in IDS:
        w.ledger.register(actor="t", forecaster=forecaster(fid, fid, "up"))
    for day in DAYS[:sessions]:
        if day == closed:
            continue
        w.at(day, 20)
        for f in w.ledger.versions().values():
            w.ledger.submit(actor="t", batch=w.batch(f, day))
    return w


def test_a_closed_day_is_voided_for_every_forecaster_at_once() -> None:
    x = DAYS[3]
    w = _world(3)  # the last two forecasts are for x
    w.at(DAYS[4], 20)
    w.learn(DAYS[4], x)
    assert void_closed_days(w.ledger, w.cal) == [x]
    assert w.ledger.voids() == [Void(session=x, calendar_fetched_on=DAYS[4])]
    assert set(Void.model_fields) == {"session", "calendar_fetched_on"}  # names nobody
    assert sum(b.target_session == x for b in w.ledger.batches()) == 2  # they stay
    assert void_closed_days(w.ledger, w.cal) == []  # once
    with pytest.raises(ForecastRefused, match="already voided"):
        w.ledger.record_void(actor="t", session=x)


def test_a_normal_session_can_never_be_voided() -> None:
    w = _world(3)
    w.at(DAYS[5], 20)
    w.learn(DAYS[5])
    for day in DAYS[:4]:
        with pytest.raises(ForecastRefused, match="had a session"):
            w.ledger.record_void(actor="t", session=day)
    assert void_closed_days(w.ledger, w.cal) == []


def test_a_day_the_ledger_holds_data_for_is_not_voided_even_if_a_calendar_denies_it() -> None:
    w = _world(4)
    w.at(DAYS[5], 20)
    hist = w.inputs("AAA", DAYS[4])
    w.ledger.resolve(actor="t", resolution=Resolution(
        session=DAYS[4], outcomes={"AAA": outcome_of(hist)}, data_hash={"AAA": hist.data_hash()},
    ))  # fmt: skip
    w.learn(DAYS[5], DAYS[2], DAYS[4])  # DAYS[2]: forecasts were made from its close
    for day in (DAYS[2], DAYS[4]):
        with pytest.raises(ForecastRefused, match="holds its data"):
            w.ledger.record_void(actor="t", session=day)


@pytest.mark.parametrize("fetched", [DAYS[0], DAYS[2]])
def test_a_calendar_fetched_before_the_day_is_refused(fetched: date) -> None:
    x = DAYS[3]
    w = _world(3)
    w.at(DAYS[4], 20)
    w.learn(fetched, x)
    assert void_closed_days(w.ledger, w.cal) == []
    with pytest.raises(ForecastRefused, match="stale calendar"):
        w.ledger.record_void(actor="t", session=x)
    assert "refused: stale calendar" in w.audit.entries()[-1].outcome
    w.learn(x, x)  # fetched on the day itself is enough
    assert void_closed_days(w.ledger, w.cal) == [x]


def test_no_calendar_date_no_coverage_or_no_forecast_is_refused() -> None:
    w = _world(3)
    w.at(DAYS[6], 20)
    with pytest.raises(ForecastRefused, match="no dated calendar"):
        w.ledger.record_void(actor="t", session=DAYS[3])
    w.learn(DAYS[-1], DAYS[5])
    with pytest.raises(ForecastRefused, match="does not cover"):
        w.ledger.record_void(actor="t", session=date(2026, 1, 2))
    with pytest.raises(ForecastRefused, match="no forecast was made"):
        w.ledger.record_void(actor="t", session=DAYS[5])


def test_a_voided_day_is_never_scored_unresolved_or_missed() -> None:
    x = DAYS[3]
    w = _world(6, closed=x)
    w.at(DAYS[7], 61)
    w.learn(DAYS[7], x)
    before = missed_sessions(w.ledger, w.cal, DAYS[0], w.clock.now())
    void_closed_days(w.ledger, w.cal)
    resolve_due(w.ledger, w.cal, w.inputs, w.clock.now(), actor="t")
    assert x not in w.ledger.resolutions()
    scored = len(w.ledger.resolutions())
    assert scored == 4  # DAYS[1], [2], [5], [6]: from the closed DAYS[3] nobody forecast [4]
    assert [(s.days, s.unresolved) for s in score(w.ledger)] == [(scored, 0)] * 2
    assert missed_sessions(w.ledger, w.cal, DAYS[0], w.clock.now()) == before
    assert x not in {m.data_session for m in record_missed(
        w.ledger, w.cal, DAYS[0], w.clock.now(), reason=lambda _d: "late")}  # fmt: skip

    w.learn(DAYS[7])  # even if a later calendar shows a session after all
    v = next(iter(w.ledger.versions()))
    with pytest.raises(ForecastRefused, match="is voided"):
        w.ledger.record_missed(
            actor="t", missed=Missed(data_session=x, reason="late", versions=(v,))
        )
    hist = w.inputs("AAA", x)
    with pytest.raises(ForecastRefused, match="voided"):
        w.ledger.resolve(actor="t", resolution=Resolution(
            session=x, outcomes={"AAA": outcome_of(hist)}, data_hash={"AAA": "x"}))  # fmt: skip


def test_checkpoints_skip_voided_days_and_are_not_blocked_by_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    x = DAYS[10]
    w = _world(33, closed=x)
    w.at(DAYS[34], 20)
    w.learn(DAYS[34], x)
    plan = w.ledger.plan
    first = plan.checkpoints[0].model_copy(update={"days": 30})
    w.ledger.plan = plan.model_copy(update={"checkpoints": (first,)})
    monkeypatch.setattr("kestrel_validation.forecast_scorer.diebold_mariano", _fixed)
    resolve_due(w.ledger, w.cal, w.inputs, w.clock.now(), actor="t")
    assert checkpoints(w.ledger) == []  # without the void, the day blocks the test for good
    void_closed_days(w.ledger, w.cal)
    (c,) = checkpoints(w.ledger)
    targets = [d for d in DAYS[1:] if d not in (x, DAYS[11])]  # nobody forecast from x
    assert (c.days, c.first_day, c.last_day) == (30, targets[0], targets[29])


def _fixed(old: list[float], new: list[float]) -> object:
    from kestrel_validation.forecast_stats import TestResult  # noqa: PLC0415

    assert len(old) == len(new) == 30
    return TestResult("dm", 30, 0.0, 0.0, 1.0)


def test_two_overlapping_runs_record_a_checkpoint_once(monkeypatch: pytest.MonkeyPatch) -> None:
    w = _world(33)
    w.at(DAYS[34], 20)
    plan = w.ledger.plan
    first = plan.checkpoints[0].model_copy(update={"days": 30})
    w.ledger.plan = plan.model_copy(update={"checkpoints": (first,)})
    monkeypatch.setattr("kestrel_validation.forecast_scorer.diebold_mariano", _fixed)
    resolve_due(w.ledger, w.cal, w.inputs, w.clock.now(), actor="t")
    other = w.open()
    other.plan = w.ledger.plan
    real = w.ledger.record_checkpoint

    def refused(*, actor: str, run: CheckpointRun) -> ForecastEntry:  # noqa: ARG001
        raise ForecastRefused("something else")

    monkeypatch.setattr(w.ledger, "record_checkpoint", refused)
    with pytest.raises(ForecastRefused, match="something else"):
        record_checkpoints(w.ledger, actor="t")  # still due: a real refusal is not hidden

    def overtaken(*, actor: str, run: CheckpointRun) -> ForecastEntry:
        assert len(record_checkpoints(other, actor="t")) == 1
        return real(actor=actor, run=run)

    monkeypatch.setattr(w.ledger, "record_checkpoint", overtaken)
    assert record_checkpoints(w.ledger, actor="t") == []
    assert len(w.ledger.checkpoint_runs()) == 1
