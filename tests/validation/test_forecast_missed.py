"""Missed sessions are written down once and never backfilled; a halt refuses forecasts."""

from __future__ import annotations

from datetime import date

import pytest
from tests.validation.forecast_world import DAYS, World, forecaster

from kestrel_core.audit import InMemoryAuditLog
from kestrel_core.kill_switch import (
    FORECASTING_SCOPE,
    GLOBAL_SCOPE,
    InMemoryKillSwitchStore,
    KillSwitches,
)
from kestrel_models.forecaster import FrozenForecaster
from kestrel_validation.forecast_daily import missed_sessions, record_missed
from kestrel_validation.forecast_intake import BatchMessage, decide_unless_halted
from kestrel_validation.forecast_ledger import (
    ExclusionRequest,
    ForecastRefused,
    Missed,
    MissedReason,
)
from kestrel_validation.submissions import Outcome


@pytest.fixture
def w() -> World:
    w = World()
    for f in (("coin_flip", "coin_flip", "up"), ("base_rate", "base_rate", "up"),
              ("rolling_std", "rolling_std", "rv")):  # fmt: skip
        w.ledger.register(actor="t", forecaster=forecaster(*f))
    return w


def _by_id(w: World) -> dict[str, FrozenForecaster]:
    return {f.forecaster_id: f for f in w.ledger.versions().values()}


def _record(w: World, why: MissedReason = "late") -> list[Missed]:
    return record_missed(w.ledger, w.cal, DAYS[0], w.clock.now(), reason=lambda _d: why)


def test_a_missed_session_is_recorded_once_with_the_versions_that_owed_it(w: World) -> None:
    fs = _by_id(w)
    w.at(DAYS[1], 20)  # DAYS[0] only supplies a previous close: nothing was owed from it
    w.ledger.submit(actor="t", batch=w.batch(fs["coin_flip"], DAYS[1]))
    w.at(DAYS[1], 60)
    assert _record(w) == []  # the lock has not passed
    w.at(DAYS[1], 61)
    (m,) = _record(w, "no_data")
    # coin_flip forecast; rolling_std is still warming up and owed nothing
    assert (m.data_session, m.reason) == (DAYS[1], "no_data")
    assert m.versions == (fs["base_rate"].version,)
    assert _record(w) == []  # once
    assert w.ledger.missed() == [m]


def test_nothing_is_owed_from_the_first_forward_session(w: World) -> None:
    """It only supplies a previous close, so no forecaster has a return to work from. The
    boundary is exact: the very next session is owed."""
    w.at(DAYS[0], 61)
    assert _record(w) == []
    w.at(DAYS[1], 61)
    assert [m.data_session for m in _record(w)] == [DAYS[1]]  # and DAYS[0] is not added
    assert missed_sessions(w.ledger, w.cal, DAYS[0], w.clock.now()) == {
        "coin_flip": 1, "base_rate": 1, "rolling_std": 0}  # fmt: skip


def test_an_outage_is_recorded_for_every_session_and_never_backfilled(w: World) -> None:
    w.at(DAYS[3], 90)
    reasons: dict[date, MissedReason] = {DAYS[1]: "halted", DAYS[2]: "no_data", DAYS[3]: "late"}
    got = record_missed(w.ledger, w.cal, DAYS[0], w.clock.now(), reason=reasons.__getitem__)
    assert {m.data_session: m.reason for m in got} == reasons
    coin = _by_id(w)["coin_flip"]
    with pytest.raises(ForecastRefused, match="late"):
        w.ledger.submit(actor="t", batch=w.batch(coin, DAYS[1]))
    assert w.ledger.batches() == []
    assert missed_sessions(w.ledger, w.cal, DAYS[0], w.clock.now())["coin_flip"] == 3


def test_the_ledger_checks_a_missed_claim_itself(w: World) -> None:
    fs = _by_id(w)
    coin, base = fs["coin_flip"].version, fs["base_rate"].version
    w.at(DAYS[0], 30)
    w.ledger.submit(actor="t", batch=w.batch(fs["coin_flip"], DAYS[0]))

    def claim(day: date, *versions: str) -> None:
        m = Missed(data_session=day, reason="late", versions=versions)
        w.ledger.record_missed(actor="t", missed=m)

    with pytest.raises(ForecastRefused, match="too early"):
        claim(DAYS[0], base)
    w.at(DAYS[0], 61)
    for bad in ((coin,), ("0" * 64,), (base, base)):
        with pytest.raises(ForecastRefused, match="was not due or did forecast"):
            claim(DAYS[0], *bad)
    claim(DAYS[0], base)
    with pytest.raises(ForecastRefused, match="already recorded"):
        claim(DAYS[0], base)


def test_a_version_registered_after_the_lock_did_not_miss_it() -> None:
    w = World()
    w.at(DAYS[1], 61)
    f = forecaster("coin_flip", "coin_flip", "up")
    w.ledger.register(actor="t", forecaster=f)
    assert _record(w) == []
    with pytest.raises(ForecastRefused, match="not due"):
        w.ledger.record_missed(
            actor="t", missed=Missed(data_session=DAYS[1], reason="late", versions=(f.version,))
        )


@pytest.mark.parametrize("how", ["forecasting", "global", "missing", "unreadable"])
def test_a_halt_refuses_a_queued_forecast_and_resuming_does_not_release_it(
    w: World, how: str
) -> None:
    store = InMemoryKillSwitchStore({GLOBAL_SCOPE: False, FORECASTING_SCOPE: False})
    ks = KillSwitches(store, InMemoryAuditLog(w.clock))

    def halted() -> bool:
        return ks.is_halted(FORECASTING_SCOPE)

    w.at(DAYS[0], 20)
    coin = _by_id(w)["coin_flip"]
    raw = BatchMessage(actor="t", body=w.batch(coin, DAYS[0])).model_dump_json().encode()
    if how == "missing":
        store = InMemoryKillSwitchStore({GLOBAL_SCOPE: False})
        ks = KillSwitches(store, InMemoryAuditLog(w.clock))
    elif how == "unreadable":
        store.fail_reads = True
    else:
        store.set(how, True)
    assert decide_unless_halted(raw, w.ledger, halted) == (
        Outcome.REFUSED, "forecasting is halted")  # fmt: skip
    assert w.ledger.batches() == []
    assert "halted" in w.audit.entries()[-1].outcome

    store.fail_reads = False
    for s in (GLOBAL_SCOPE, FORECASTING_SCOPE):
        store.set(s, False)
    assert w.ledger.batches() == []  # acknowledged as refused; a new one must be sent in time
    assert decide_unless_halted(raw, w.ledger, halted)[0] is Outcome.RECORDED


def test_a_forecaster_still_warming_up_after_an_exclusion_owes_nothing() -> None:
    """An excluded session costs two returns, so the warm-up ends two sessions later."""
    w = World()
    f = forecaster("rolling_std", "rolling_std", "rv")
    w.ledger.register(actor="t", forecaster=f)
    n = f.min_history
    w.broken = {DAYS[3]}
    w.at(DAYS[4], 0)
    for sym in f.fits:
        w.ledger.exclude(
            actor="t",
            request=ExclusionRequest(
                symbol=sym, session=DAYS[3], approved_by="owner", approved_on=DAYS[4]
            ),
        )
    for i, owed in ((n, 0), (n + 1, 0), (n + 2, 1)):
        w.at(DAYS[i], 61)
        assert missed_sessions(w.ledger, w.cal, DAYS[0], w.clock.now())["rolling_std"] == owed
