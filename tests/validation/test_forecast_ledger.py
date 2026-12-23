"""The forecast ledger refuses anything late, edited, foreign or tampered with."""

from __future__ import annotations

import json
import time
from collections.abc import Collection
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.validation.forecast_world import CUT, DAYS, EARLY, SYMS, World, forecaster, past

from kestrel_models.base import DailySeries
from kestrel_models.forecaster import FrozenForecaster, freeze
from kestrel_validation.chain_store import CheckpointAnchor
from kestrel_validation.forecast_intake import BatchMessage, VersionMessage, decide_forecast
from kestrel_validation.forecast_ledger import (
    FileObjects,
    ForecastIntegrityError,
    ForecastRefused,
    forecast_store,
    load_alpha_plan,
)
from kestrel_validation.submissions import Outcome

D = DAYS[0]


@pytest.fixture
def w() -> World:
    return World()


@pytest.fixture
def coin(w: World) -> FrozenForecaster:
    f = forecaster("coin_flip", "coin_flip", "up")
    w.ledger.register(actor="t", forecaster=f)
    return f


def test_a_timely_batch_is_recorded_with_governance_time(w: World, coin: FrozenForecaster) -> None:
    w.at(D, 20)
    b = w.batch(coin, D)
    w.at(D, 60)  # the last allowed instant
    e = w.ledger.submit(actor="t", batch=b)
    assert e.timestamp == w.close(D) + timedelta(minutes=60)
    assert w.ledger.batches() == [b]


def test_a_forecaster_that_sees_the_future_is_refused(w: World, coin: FrozenForecaster) -> None:
    """It can only know the outcome after the target closes: far past the lock. It
    cannot hide that, because the ledger uses governance's own clock."""
    w.at(D, 20)
    honest = w.batch(coin, D)
    w.at(DAYS[1], 1)
    ret = w.inputs(SYMS[0], DAYS[1]).ret[-1]
    seer = honest.model_copy(update={
        "values": {s: {"up": 0.99 if ret > 0 else 0.01} for s in SYMS}})  # fmt: skip
    with pytest.raises(ForecastRefused, match="late"):
        w.ledger.submit(actor="t", batch=seer)  # issued_at backdated, still refused
    # Claiming a later data cutoff is refused even in time.
    w.at(DAYS[2], 5)
    peek = w.batch(coin, DAYS[2]).model_copy(update={"data_cutoff": w.close(DAYS[3])})
    with pytest.raises(ForecastRefused, match="cutoff"):
        w.ledger.submit(actor="t", batch=peek)


@pytest.mark.parametrize(
    ("day", "minutes", "ok"),
    [(D, 60, True), (D, 60.02, False), (EARLY, 60, True), (EARLY, 61, False)],
)
def test_lock_follows_the_calendar_close(
    w: World, coin: FrozenForecaster, day: date, minutes: float, *, ok: bool
) -> None:
    w.at(day, 1)
    b = w.batch(coin, day)
    w.at(day, minutes)
    if ok:
        w.ledger.submit(actor="t", batch=b)
        return
    with pytest.raises(ForecastRefused, match="late"):
        w.ledger.submit(actor="t", batch=b)


def test_batch_rules(w: World, coin: FrozenForecaster) -> None:
    w.at(D, 20)
    b = w.batch(coin, D)
    bad: list[tuple[dict[str, Any], str]] = [
        ({"version": "0" * 64}, "unregistered"),
        ({"target_session": DAYS[2]}, "next session"),
        ({"issued_at": w.close(D) - timedelta(seconds=1)}, "issued_at"),
        ({"issued_at": w.close(D) + timedelta(minutes=30)}, "issued_at"),
        ({"inputs_hash": dict.fromkeys(SYMS, "0" * 64)}, "inputs_hash"),
        ({"values": {SYMS[0]: {"up": 0.5}}, "inputs_hash": {SYMS[0]: "0"}}, "every registered"),
        ({"data_session": D - timedelta(1), "data_cutoff": w.close(D)}, "session|calendar"),
    ]
    for change, why in bad:
        with pytest.raises(Exception, match=why):
            w.ledger.submit(actor="t", batch=b.model_copy(update=change))
    assert w.ledger.batches() == []
    w.ledger.submit(actor="t", batch=b)
    edited = b.model_copy(update={"values": {s: {"up": 0.6} for s in SYMS}})
    with pytest.raises(ForecastRefused, match="already forecast"):
        w.ledger.submit(actor="t", batch=edited)
    assert any("refused" in e.outcome for e in w.audit.entries())


def test_registration_rules(w: World) -> None:
    with pytest.raises(ForecastRefused, match="recorded ladder"):
        w.ledger.register(actor="t", forecaster=forecaster("momentum", "momentum", "up"))
    lost = {"steps": [{"challenger": "momentum", "passed": False}]}
    w.ledger.record_ladder(actor="t", report=lost)
    with pytest.raises(ForecastRefused, match="recorded ladder"):
        w.ledger.register(actor="t", forecaster=forecaster("momentum", "momentum", "up"))
    # A reference's name does not smuggle in another model, even a ladder winner (below).
    with pytest.raises(ForecastRefused, match="reserved"):
        w.ledger.register(actor="t", forecaster=forecaster("coin_flip", "momentum", "up"))
    won = {"steps": [{"challenger": "momentum", "passed": True}]}
    w.ledger.record_ladder(actor="t", report=won)
    w.ledger.register(actor="t", forecaster=forecaster("momentum", "momentum", "up"))
    with pytest.raises(ForecastRefused, match="reserved"):
        w.ledger.register(actor="t", forecaster=forecaster("coin_flip", "momentum", "up"))

    sealed = [past(s, last=date(2025, 6, 18)) for s in SYMS]
    with pytest.raises(ForecastRefused, match="fitted on data"):
        w.ledger.register(
            actor="t", forecaster=freeze("base_rate", "base_rate", ["up"], sealed, CUT)
        )
    other = freeze("rolling_std", "rolling_std", ["vol_high"], [past(s) for s in SYMS],
                   dict.fromkeys(SYMS, 9.0))  # fmt: skip
    with pytest.raises(ForecastRefused, match="cut differs"):
        w.ledger.register(actor="t", forecaster=other)
    w.ledger.register(
        actor="t", forecaster=forecaster("rolling_std", "rolling_std", "vol_high", "rv")
    )
    assert w.ledger.trial_count() == 3


def test_only_owner_reviewed_versions_register(w: World) -> None:
    good = forecaster("h001_band", "rolling_std", "inside_1", "inside_165")
    w.approved = {good.version}.__contains__
    c = good.calibration[SYMS[0]]
    grid = c.model_copy(update={"abs_z": (9.0,) * len(c.abs_z)})
    fake = good.model_copy(update={"calibration": {**good.calibration, SYMS[0]: grid}})
    with pytest.raises(ForecastRefused, match="owner-reviewed"):
        w.ledger.register(actor="t", forecaster=fake)
    w.ledger.register(actor="t", forecaster=good)


def test_values_must_be_the_registered_models_own(w: World, coin: FrozenForecaster) -> None:
    """Otherwise many models hide behind one trial, or a baseline is sabotaged."""
    w.at(D, 20)
    b = w.batch(coin, D)
    other = b.model_copy(update={"values": {**b.values, SYMS[1]: {"up": 0.51}}})
    with pytest.raises(ForecastRefused, match="not the registered model"):
        w.ledger.submit(actor="t", batch=other)
    roll = forecaster("rolling_std", "rolling_std", "rv")
    w.ledger.register(actor="t", forecaster=roll)
    early = b.model_copy(update={"forecaster_id": "rolling_std", "version": roll.version,
                                 "values": {s: {"rv": 1.0} for s in SYMS}})  # fmt: skip
    with pytest.raises(ForecastRefused, match="cannot forecast"):  # 1 session, needs 20
        w.ledger.submit(actor="t", batch=early)
    w.ledger.submit(actor="t", batch=b)


def test_the_lock_is_checked_again_after_the_slow_rebuild(
    w: World, coin: FrozenForecaster, monkeypatch: pytest.MonkeyPatch
) -> None:
    w.at(D, 59.9)
    b, read = w.batch(coin, D), w.inputs

    def slow(symbol: str, day: date, excluded: Collection[date]) -> DailySeries:
        w.at(D, 61)
        return read(symbol, day, excluded)

    monkeypatch.setattr(w.ledger, "_inputs", slow)
    with pytest.raises(ForecastRefused, match="late"):
        w.ledger.submit(actor="t", batch=b)
    assert w.ledger.batches() == []


def test_a_reader_waits_for_a_run_between_an_entry_and_its_checkpoint(
    w: World, coin: FrozenForecaster, monkeypatch: pytest.MonkeyPatch
) -> None:
    w.at(DAYS[1], 20)
    w.ledger.submit(actor="t", batch=w.batch(coin, DAYS[1]))
    head = w.objects.data["head.json"]
    entries = w.ledger.entries()
    behind = json.dumps({"seq": len(entries) - 1, "hash": entries[-2].hash}).encode()
    waits: list[float] = []

    def pause(s: float) -> None:
        waits.append(s)
        if len(waits) == 2:
            w.objects.data["head.json"] = head  # the other run finishes

    monkeypatch.setattr(time, "sleep", pause)
    w.objects.data["head.json"] = behind
    assert w.open().entries() == entries
    assert len(waits) == 2
    w.objects.data["head.json"] = behind  # a real crash: nobody finishes it
    with pytest.raises(ForecastIntegrityError):
        w.open().entries()
    assert len(waits) == 5


def test_tampering_and_truncation_are_detected(w: World, coin: FrozenForecaster) -> None:
    w.at(D, 5)
    w.ledger.submit(actor="t", batch=w.batch(coin, D))
    name = sorted(n for n in w.objects.data if n.startswith("forecasts/"))[-1]
    raw = w.objects.data[name]
    body = json.loads(raw)
    body["body"]["values"][SYMS[0]]["up"] = 0.9
    w.objects.data[name] = json.dumps(body).encode()
    with pytest.raises(ForecastIntegrityError):
        w.open().entries()
    del w.objects.data[name]
    with pytest.raises(ForecastIntegrityError, match="checkpoint"):
        w.open().entries()
    w.objects.data[name] = raw
    assert len(w.open().entries()) == 2


def test_intake_outcomes(w: World) -> None:
    f = forecaster("coin_flip", "coin_flip", "up")
    v = VersionMessage(actor="fc", body=f).model_dump_json().encode()
    assert decide_forecast(v, w.ledger)[0] is Outcome.RECORDED
    assert decide_forecast(v, w.ledger)[0] is Outcome.DUPLICATE
    w.at(D, 5)
    b = w.batch(f, D)
    m = BatchMessage(actor="fc", body=b).model_dump_json().encode()
    assert decide_forecast(m, w.ledger)[0] is Outcome.RECORDED
    assert decide_forecast(m, w.ledger)[0] is Outcome.DUPLICATE
    e = b.model_copy(update={"values": {s: {"up": 0.7} for s in SYMS}})
    m2 = BatchMessage(actor="fc", body=e).model_dump_json().encode()
    assert decide_forecast(m2, w.ledger)[0] is Outcome.REFUSED
    for junk in (b"{", b"x" * 300_000, b'{"kind":"resolution"}', m.replace(b"0.5", b"NaN")):
        assert decide_forecast(junk, w.ledger)[0] is Outcome.REFUSED
    # Governance cannot rebuild the inputs: not a decision, the message stays queued.
    w.at(DAYS[1], 5)
    m3 = BatchMessage(actor="fc", body=w.batch(f, DAYS[1])).model_dump_json().encode()
    w.broken.add(DAYS[1])
    with pytest.raises(OSError, match="no data"):
        decide_forecast(m3, w.ledger)


def test_rehearsal_files_never_overwrite(tmp_path: Path) -> None:
    o = FileObjects(tmp_path)
    assert o.create("forecasts/1.json", b"a")
    assert not o.create("forecasts/1.json", b"b")
    assert o.read("forecasts/1.json") == b"a"
    o.put("head.json", b"1")
    o.put("head.json", b"2")
    assert o.read("head.json") == b"2"
    assert o.read("nope") is None
    assert [p.name for p in tmp_path.rglob(".*")] == []
    assert forecast_store(FileObjects(tmp_path / "new")).entries() == []
    assert CheckpointAnchor(o, "missing").read() is None


def test_alpha_plan_is_the_owners_and_has_no_default(tmp_path: Path) -> None:
    p = load_alpha_plan()
    assert [(c.days, c.alpha) for c in p.checkpoints] == [(60, 0.005), (120, 0.015), (250, 0.03)]
    assert p.lock_minutes == 60
    with pytest.raises(ForecastIntegrityError):
        load_alpha_plan(tmp_path / "missing.json")
    body = json.loads(p.model_dump_json())
    body["checkpoints"][0]["alpha"] = 0.02
    (tmp_path / "x.json").write_text(json.dumps(body))
    with pytest.raises(ForecastIntegrityError, match="exceeds"):
        load_alpha_plan(tmp_path / "x.json")
