"""The reviewed settings are the ones in use, and the new record formats stay optional."""

from __future__ import annotations

import json
import shutil
from datetime import date
from pathlib import Path

import pytest
from pydantic import ValidationError
from tests.validation.forecast_world import DAYS, World, forecaster
from tests.validation.test_guards import ROOT

from kestrel_lake.forward import load_forward_policy
from kestrel_models import DailySeries
from kestrel_validation import forecast_settings as fs
from kestrel_validation.forecast_freeze import load_forecasters
from kestrel_validation.forecast_ledger import Batch, ForecastRefused
from kestrel_validation.forecast_limits import LIMITS

CONFIG = ROOT / "config"
FIRST = load_forward_policy().forward_start
OLD_BATCH = {"forecaster_id", "version", "data_session", "target_session", "issued_at",
             "data_cutoff", "inputs_hash", "values"}  # fmt: skip


def test_the_reviewed_file_is_what_the_code_does() -> None:
    """If this fails, a setting changed: that needs the owner, not a new file."""
    assert fs.check_settings(CONFIG, forward_start=FIRST) == fs.recorded_settings(CONFIG).sha256
    want = fs.recorded_settings(CONFIG)
    assert want.feed == "sip"
    for f in load_forecasters(CONFIG):
        assert {k: dict(x.libraries) for k, x in f.fits.items()} == dict.fromkeys(
            f.fits, want.libraries)  # fmt: skip


@pytest.mark.parametrize(
    ("field", "value"),
    [("feed", "iex"), ("lock_minutes", 59), ("min_coverage", 0.5), ("probability_range", [0, 1]),
     ("forecasters", {"ewma": "0" * 64}), ("libraries", {"numpy": "0"})],
)  # fmt: skip
def test_any_difference_stops_the_run(tmp_path: Path, field: str, value: object) -> None:
    config = tmp_path / "config"
    shutil.copytree(CONFIG, config)
    path = config / "governance" / "forecast_settings.json"
    body = json.loads(path.read_text())
    path.write_text(json.dumps({**body, field: value}))
    with pytest.raises(fs.SettingsMismatch, match=rf": {field}$"):
        fs.check_settings(config, forward_start=FIRST)


def test_a_missing_or_unreadable_file_stops_the_run(tmp_path: Path) -> None:
    config = tmp_path / "config"
    shutil.copytree(CONFIG, config)
    path = config / "governance" / "forecast_settings.json"
    for text in ("{}", "not json"):
        path.write_text(text)
        with pytest.raises(fs.SettingsMismatch, match="unusable"):
            fs.check_settings(config, forward_start=FIRST)
    path.unlink()
    with pytest.raises(fs.SettingsMismatch, match="unusable"):
        fs.check_settings(config, forward_start=FIRST)


def test_limits_catch_a_unit_error_and_name_no_value() -> None:
    def problem(ret: float, rv: float) -> str | None:
        return LIMITS.problem(DailySeries("QQQ", (date(2030, 1, 2),), (ret,), (rv,)))

    assert problem(-12.0, 150.0) is None  # a crash is not an error
    assert problem(0.0, 0.02) is None  # nor is a very quiet day
    for ret, rv in ((0.01, 0.0001), (1.0, 10_000.0), (90.0, 2000.0)):  # fractions, bp, price
        text = problem(ret, rv)
        assert text is not None
        assert str(rv) not in text
    assert LIMITS.forecast_problem("QQQ", {"rv": 0.0001}) is not None
    assert LIMITS.forecast_problem("QQQ", {"rv": 1.0, "up": 0.5}) is None


def _due() -> tuple[World, Batch]:
    w = World()
    f = forecaster("coin_flip", "coin_flip", "up")
    w.ledger.register(actor="t", forecaster=f)
    w.at(DAYS[1], 25)
    return w, w.batch(f, DAYS[1])


def test_a_batch_without_the_hash_is_written_exactly_as_before() -> None:
    _, old = _due()
    assert set(old.model_dump(mode="json")) == set(json.loads(old.model_dump_json())) == OLD_BATCH
    new = old.model_copy(update={"settings_hash": "a" * 64})
    assert set(new.model_dump(mode="json")) == {*OLD_BATCH, "settings_hash"}
    assert Batch.model_validate_json(new.model_dump_json()) == new
    with pytest.raises(ValidationError):
        Batch.model_validate({**old.model_dump(), "settings_hash": "short"})


def test_governance_refuses_other_settings() -> None:
    w, b = _due()
    mine, other = "a" * 64, "b" * 64
    w.settings_hash, w.require_settings = mine, True
    strict = w.open()
    for bad in (None, other):
        with pytest.raises(ForecastRefused, match="settings mismatch"):
            strict.submit(actor="t", batch=b.model_copy(update={"settings_hash": bad}))
    e = strict.submit(actor="t", batch=b.model_copy(update={"settings_hash": mine}))
    assert e.body["settings_hash"] == mine
    w.settings_hash = other  # later settings never make an earlier entry unreadable
    assert len(w.open().batches()) == 1
