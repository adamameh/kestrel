"""Part C of the 2026-12-24 audit: a day that cannot be trusted stops before a forecast is
locked, the miss is recorded with its reason, and the owner is told."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import date
from typing import Any

import pytest
from scripts import forecast_cloud as job
from tests.validation import test_forecast_cloud as h
from tests.validation.forecast_cloud_history import after, official_day, steps

from kestrel_lake.snapshot import read_manifest
from kestrel_validation import forecast_limits, forecast_settings
from kestrel_validation.forecast_intake import sender, shown

c = h.c  # the fixture
D1, D2, D3 = h.D1, h.D2, h.D3
Lines = Callable[[], list[dict[str, Any]]]


@pytest.fixture
def lines(capsys: pytest.CaptureFixture[str]) -> Lines:
    return lambda: [json.loads(x) for x in capsys.readouterr().out.splitlines()]


def _alerts(said: list[dict[str, Any]]) -> list[str]:
    return [x["kestrel_alert"] for x in said if "kestrel_alert" in x]


def _ran(said: list[dict[str, Any]]) -> list[str]:
    return [x["message"] for x in said if x.get("kestrel_event") == "govern_ran"]


def _missed(c: h.Cloud) -> list[tuple[str, str]]:
    return [(m["data_session"], m["reason"]) for m in c.of("missed")]


def _inner(c: h.Cloud, day: date, body: bytes) -> None:
    m = read_manifest(c.forward, day)
    assert m is not None
    c.forward.data[f"snapshots/{day}/{m.attempt}/manifest.json"] = body
    files = {**m.files, "manifest.json": hashlib.sha256(body).hexdigest()}
    new = m.model_copy(update={"files": files}).model_dump_json(exclude_none=True)
    c.forward.data[f"snapshots/{day}.json"] = new.encode()


def _afternoon(c: h.Cloud, day: date) -> None:
    for minutes, cmd in ((23, "govern"), (26, "forecast"), (33, "govern"), (63, "govern"),
                         (73, "govern")):  # fmt: skip
        c.at(day, minutes)
        c.run(cmd)


# ------------------------------------------------------------------ the pass line
def test_the_pass_line_counts_what_happened(c: h.Cloud, lines: Lines) -> None:
    after(c, 2)
    lines()
    steps(c, D3, (10, "govern"), (20, "ingest"), (23, "govern"), (26, "forecast"),
          (33, "govern"), (63, "govern"), (73, "govern"))  # fmt: skip
    said = lines()
    assert _ran(said) == [
        "pass complete: idle, chain not read",
        "pass complete: accepted 0, rejected 0, missed 0, scored 0, chain ok",
        "pass complete: accepted 2, rejected 0, missed 0, scored 0, chain ok",
        "pass complete: accepted 0, rejected 0, missed 0, scored 0, chain ok",
        "pass complete: idle, chain not read",
    ]
    assert _alerts(said) == []
    steps(c, h.D4, (20, "ingest"), (23, "govern"))
    assert _ran(lines()) == ["pass complete: accepted 0, rejected 0, missed 0, scored 1, chain ok"]


def test_a_rejection_is_logged_alerted_and_becomes_the_reason(c: h.Cloud, lines: Lines) -> None:
    after(c, 1)
    steps(c, D2, (20, "ingest"), (23, "govern"), (26, "forecast"))
    for i, raw in enumerate(c.queue):
        m = json.loads(raw)
        m["body"]["values"]["QQQ"]["up"] = 0.77
        c.queue[i] = json.dumps(m).encode()
    lines()
    c.at(D2, 33)
    assert c.run("govern") == 1
    said = lines()
    warned = [x for x in said if x["severity"] == "WARNING"]
    assert len(warned) == 2
    assert {x["message"].split(": ", 1)[1] for x in warned} == {
        f"{k}: QQQ: values are not the registered model's forecast"
        for k in ("coin_flip", "base_rate")}  # fmt: skip
    assert _alerts(said) == ["forecast_rejected"]  # one email, both reasons
    assert _ran(said) == [
        "pass needs attention: accepted 0, rejected 2, missed 0, scored 0, chain ok"]  # fmt: skip
    assert "0.77" not in json.dumps(said)
    c.at(D2, 63)
    c.run("govern")
    assert _missed(c) == [(str(D2), "rejected")]
    assert _ran(lines()) == ["pass complete: accepted 0, rejected 0, missed 1, scored 0, chain ok"]


def test_a_late_forecast_is_a_warning_and_the_missed_email_covers_it(
    c: h.Cloud, lines: Lines
) -> None:
    after(c, 1)
    steps(c, D2, (20, "ingest"), (23, "govern"), (26, "forecast"))
    lines()
    c.at(D2, 63)
    assert c.run("govern") == 0
    said = lines()
    assert [x["severity"] for x in said if x.get("kestrel_event") == "forecast_rejected"] == [
        "WARNING", "WARNING"]  # fmt: skip
    assert _alerts(said) == ["missed"]
    assert _missed(c) == [(str(D2), "late")]


def test_untrusted_text_is_never_repeated() -> None:
    assert sender(b"\xff not json", {"ewma"}) == ("unknown sender", "")
    assert shown("QQQ: the registered model cannot forecast: 712.5") == "QQQ: the registered model"


# ------------------------------------------------------------------ the five stops
@pytest.mark.parametrize("inner", [b'{"feed": "iex"}', b"{}"])
def test_wrong_or_missing_feed(c: h.Cloud, lines: Lines, inner: bytes) -> None:
    after(c, 1)
    steps(c, D2, (20, "ingest"))
    _inner(c, D2, inner)
    lines()
    _afternoon(c, D2)
    assert _missed(c) == [(str(D2), "wrong_feed")]
    assert (c.queue, c.of("batch")) == ([], [])
    said = _alerts(lines())
    assert said.count("bad_snapshot") == said.count("missed") == 1


def test_incomplete_data_sealed_after_the_lock(c: h.Cloud, lines: Lines) -> None:
    after(c, 1)
    c.alpaca.bar_days = lambda d: d.weekday() < 5 and d != D2
    lines()
    c.at(D2, 20)
    assert c.run("ingest") == 1  # not sealed, retried
    c.at(D2, 61)
    assert c.run("ingest") == 1  # sealed for the record, and no longer silent
    said = lines()
    assert _alerts(said) == ["bad_data", "bad_data"]
    assert "sealed after the lock" in said[-1]["message"]
    c.at(D2, 63)
    c.run("govern")
    assert _missed(c) == [(str(D2), "incomplete_data")]


def test_other_settings_stop_the_day_and_record_why(
    c: h.Cloud, lines: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    after(c, 1)
    steps(c, D2, (20, "ingest"), (23, "govern"), (26, "forecast"))
    assert len(c.queue) == 2  # sent before the settings changed
    lines()

    def differ(*_a: object, **_k: object) -> str:
        raise forecast_settings.SettingsMismatch("settings differ from the reviewed file: feed")

    monkeypatch.setattr(forecast_settings, "check_settings", differ)
    c.at(D2, 33)
    assert c.run("govern") == 1
    assert c.run("forecast") == 1
    assert c.of("batch") == []
    c.at(D2, 63)
    assert c.run("govern") == 1
    assert c.of("batch") == []
    assert _missed(c) == [(str(D2), "settings_mismatch")]
    said = lines()
    assert _alerts(said).count("settings_mismatch") == 1
    assert _ran(said)[-1].startswith("pass needs attention: accepted 0, rejected 2, missed 1")
    assert f"scoreboard/{D2}.json" not in c.forward.data


def test_a_forecast_made_under_other_settings(c: h.Cloud, lines: Lines) -> None:
    after(c, 1)
    steps(c, D2, (20, "ingest"), (23, "govern"), (26, "forecast"))
    for i, raw in enumerate(c.queue):
        m = json.loads(raw)
        m["body"]["settings_hash"] = "0" * 64
        c.queue[i] = json.dumps(m).encode()
    lines()
    c.at(D2, 33)
    assert c.run("govern") == 1
    assert _alerts(lines()) == ["forecast_rejected"]
    c.at(D2, 63)
    c.run("govern")
    assert _missed(c) == [(str(D2), "settings_mismatch")]


def test_values_out_of_range(c: h.Cloud, lines: Lines, monkeypatch: pytest.MonkeyPatch) -> None:
    """Prices whose returns no market makes: neither side forecasts from them."""
    after(c, 1)
    steps(c, D2, (20, "ingest"))
    tight = forecast_limits.LIMITS.model_copy(update={"max_variance": 1e-2})
    monkeypatch.setattr("kestrel_validation.forecast_cloud.LIMITS", tight)
    monkeypatch.setattr("kestrel_validation.forecast_daily.LIMITS", tight)
    lines()
    _afternoon(c, D2)
    assert _missed(c) == [(str(D2), "out_of_range")]
    assert (c.queue, c.of("batch")) == ([], [])
    said = lines()
    assert {"bad_data", "forecast_failed", "missed"} <= set(_alerts(said))
    assert "out of range" in json.dumps(said)


def test_governance_itself_refuses_values_out_of_range(
    c: h.Cloud, lines: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    after(c, 1)
    steps(c, D2, (20, "ingest"), (23, "govern"), (26, "forecast"))
    tight = forecast_limits.LIMITS.model_copy(update={"max_variance": 1e-2})
    monkeypatch.setattr("kestrel_validation.forecast_ledger.LIMITS", tight)
    lines()
    c.at(D2, 33)
    assert c.run("govern") == 1
    assert c.of("batch") == []
    c.at(D2, 63)
    c.run("govern")
    assert _missed(c) == [(str(D2), "out_of_range")]


def test_a_broken_chain_is_noted_and_entered_after_the_repair(c: h.Cloud, lines: Lines) -> None:
    after(c, 1)
    key = sorted(k for k in c.ledger.data if k.startswith("forecasts/"))[-1]
    good = c.ledger.data[key]
    broken = json.loads(good)
    broken["actor"] = "someone"
    steps(c, D2, (20, "ingest"))
    c.ledger.data[key] = json.dumps(broken).encode()
    ledger = dict(c.ledger.data)
    lines()
    _afternoon(c, D2)
    said = lines()
    assert c.ledger.data == ledger  # nothing is added to a broken chain
    assert set(_alerts(said)) == {"chain_broken"}
    assert _ran(said)[-1].endswith("chain broken")
    assert c.queue == []
    assert json.loads(c.forward.data[f"state/{D2}/stopped.json"]) == {"reason": "chain_broken"}
    c.ledger.data[key] = good
    c.at(D2, 83)
    assert c.run("govern") == 0
    assert _missed(c) == [(str(D2), "chain_broken")]


# ------------------------------------------------------------------ what used to be silent
def test_a_session_that_cannot_be_scored_alerts_once(
    c: h.Cloud, lines: Lines, monkeypatch: pytest.MonkeyPatch
) -> None:
    after(c, 3)
    tight = forecast_limits.LIMITS.model_copy(update={"max_variance": 1e-2})
    monkeypatch.setattr("kestrel_validation.forecast_scorer.LIMITS", tight)
    lines()
    steps(c, h.D4, (20, "ingest"), (23, "govern"), (33, "govern"))
    assert c.of("resolution") == []  # a wrong outcome would be permanent
    assert _alerts(lines()) == ["unresolved"]


def test_an_unreadable_snapshot_does_not_block_the_days_after_it(c: h.Cloud, lines: Lines) -> None:
    after(c, 1)
    steps(c, D2, (20, "ingest"))
    good = c.forward.data[f"snapshots/{D2}.json"]
    steps(c, D3, (20, "ingest"))
    c.forward.data[f"snapshots/{D2}.json"] = b"{not json"
    lines()
    c.at(D3, 63)
    assert c.run("govern") == 0
    assert _missed(c) == [(str(D2), "incomplete_data"), (str(D3), "late")]
    assert good


def test_the_old_image_names_are_used_while_only_old_records_are_written(
    c: h.Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(forecast_settings, "WRITE_NEW_FORMAT", False)
    after(c, 1)
    steps(c, D2, (20, "ingest"))
    _inner(c, D2, b'{"feed": "iex"}')
    _afternoon(c, D2)
    assert _missed(c) == [(str(D2), "no_data")]


def test_warnings_do_not_email(capsys: pytest.CaptureFixture[str]) -> None:
    job.warn("x", "y")
    line = json.loads(capsys.readouterr().out)
    assert line["severity"] == "WARNING"
    assert "kestrel_alert" not in line


def test_a_normal_day_after_a_stopped_one(c: h.Cloud) -> None:
    after(c, 1)
    steps(c, D2, (63, "ingest"), (66, "govern"))
    assert _missed(c) == [(str(D2), "no_data")]
    official_day(c, D3)
    assert len(c.of("batch")) == 2
