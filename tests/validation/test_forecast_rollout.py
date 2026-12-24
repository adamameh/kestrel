"""Dec 24 state, the Dec 28 forecast, the Dec 29 score, across B1 and B2 and back.

B1 reads old and new records and writes old ones; B2 writes new ones. ``WRITE_NEW_FORMAT``
is the whole difference (kestrel_validation.forecast_settings). Fake data, fake cloud.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import date, timedelta

import pytest
from tests.validation import test_forecast_cloud as h
from tests.validation.forecast_cloud_history import State, restore, save, steps
from tests.validation.test_guards import ROOT

from kestrel_lake.snapshot import read_manifest
from kestrel_validation import forecast_settings

c = h.c  # the fixture
D24, D28, D29, D30 = h.D4, date(2026, 12, 28), date(2026, 12, 29), date(2026, 12, 30)
OLD_SNAPSHOT = {"created_at", "calendar_start", "calendar_end", "sessions", "session", "attempt",
                "files"}  # fmt: skip
MORNING = ((20, "ingest"), (23, "govern"), (26, "forecast"))
REST = ((33, "govern"), (63, "govern"), (69, "digest"))
Image = Callable[[str], None]
_DEC24: list[State] = []


@pytest.fixture
def image(monkeypatch: pytest.MonkeyPatch) -> Image:
    def run(name: str) -> None:
        monkeypatch.setattr(forecast_settings, "WRITE_NEW_FORMAT", name == "B2")

    return run


def _dec24(c: h.Cloud, image: Image) -> None:
    """As it really was: started on the evening of the 23rd, first forecasts on the 24th,
    everything in the old format."""
    image("B1")
    if not _DEC24:
        c.at(h.D3, 190)
        assert c.run("init") == 0
        steps(c, D24, *MORNING, *REST)
        _DEC24.append(save(c))
    restore(c, _DEC24[0])
    assert [e.kind for e in c.entries()] == ["ladder"] * 4 + ["version"] * 6 + ["batch"] * 2
    m = json.loads(c.forward.data[f"snapshots/{D24}.json"])
    assert set(m) == OLD_SNAPSHOT
    assert all("settings_hash" not in b for b in c.of("batch"))


# (image on the 28th, image on the 29th, image on the 30th)
@pytest.mark.parametrize(
    "images", [("B1", "B2", "B2"), ("B2", "B1", "B1"), ("B2", "B2", "B1"), ("B1", "B1", "B2")]
)
def test_forecasts_and_scores_go_on_across_the_change_and_back(
    c: h.Cloud,
    capsys: pytest.CaptureFixture[str],
    image: Image,
    images: tuple[str, str, str],
) -> None:
    _dec24(c, image)
    before = dict(c.ledger.data)
    capsys.readouterr()
    for day, name in zip((D28, D29, D30), images, strict=True):
        image(name)
        steps(c, day, *MORNING, *REST)
        mine = [b for b in c.of("batch") if b["data_session"] == str(day)]
        assert {b["forecaster_id"] for b in mine} == {"coin_flip", "base_rate"}
        assert all(("settings_hash" in b) == (name == "B2") for b in mine)
        m = read_manifest(c.forward, day)
        assert m is not None
        assert m.feed == ("sip" if name == "B2" else None)
        if day == D29:  # the forecasts of the 24th were for the 28th
            assert [r["session"] for r in c.of("resolution")] == [str(D28)]
    assert [r["session"] for r in c.of("resolution")] == [str(D28), str(D29)]
    assert c.of("missed") == []
    assert h.alerts(capsys) == []
    assert c.run("verify") == 0  # every entry parses, and the chain and checkpoint agree
    assert {k: c.ledger.data[k] for k in before if k.startswith("forecasts/")} == {
        k: v for k, v in before.items() if k.startswith("forecasts/")}  # fmt: skip


def test_a_rollback_in_the_middle_of_an_afternoon_loses_nothing(
    c: h.Cloud, capsys: pytest.CaptureFixture[str], image: Image
) -> None:
    _dec24(c, image)
    image("B2")
    steps(c, D28, *MORNING)  # the new-format forecasts are still in the queue
    assert all(b'"settings_hash"' in raw for raw in c.queue)
    image("B1")
    steps(c, D28, *REST)
    assert len([b for b in c.of("batch") if b["data_session"] == str(D28)]) == 2
    assert h.alerts(capsys) == []


def test_changed_settings_stop_every_job_before_anything_is_locked(
    c: h.Cloud, monkeypatch: pytest.MonkeyPatch, image: Image
) -> None:
    _dec24(c, image)
    image("B2")
    steps(c, D28, (20, "ingest"))
    ledger = dict(c.ledger.data)
    monkeypatch.setattr(forecast_settings, "SIP_LAG", timedelta(minutes=32))
    for minutes, cmd in ((23, "govern"), (26, "forecast"), (33, "govern")):
        c.at(D28, minutes)
        assert c.run(cmd) == 1, cmd
    assert (c.queue, c.ledger.data) == ([], ledger)


def test_which_image_this_is() -> None:
    """The one line that separates B1 from B2."""
    src = ROOT / "packages/kestrel_validation/src/kestrel_validation/forecast_settings.py"
    assert "WRITE_NEW_FORMAT: bool = False\n" in src.read_text()
