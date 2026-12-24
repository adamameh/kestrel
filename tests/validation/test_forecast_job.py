"""scripts/forecast_job.py end to end: freeze, init, two daily runs. Fake Alpaca,
temporary folders, no network, no cloud."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from scripts import forecast_job as job
from tests.ingest.fakes import FakeAlpaca
from tests.validation.forecast_world import past
from tests.validation.ladder_world import cutoffs

from kestrel_core.clock import FakeClock
from kestrel_lake import forward
from kestrel_models import DailySeries
from kestrel_validation.forecast_freeze import load_cuts, load_forecasters
from kestrel_validation.ladder import OUT_DIR, SYMBOLS

REPO = Path(__file__).resolve().parents[2]

FIRST = date(2026, 12, 21)
DAYS = [d for d in (FIRST + timedelta(i) for i in range(30)) if d.weekday() < 5]


@pytest.fixture
def clock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    series: list[DailySeries] = [past(s, 1100) for s in SYMBOLS]
    clock = FakeClock(datetime(2026, 12, 21, 12, tzinfo=UTC))
    fake = FakeAlpaca(sessions=dict.fromkeys(DAYS, ("09:30", "16:00")))
    (tmp_path / "config" / "governance").mkdir(parents=True)
    out = tmp_path / OUT_DIR
    out.mkdir(parents=True)
    hashes = {s.symbol: s.data_hash() for s in series}
    cut = cutoffs(1000, 21, 2377, 4)
    monkeypatch.setattr(job, "load_cutoffs", lambda: cut)
    for kind in ("variance", "prob_up"):
        body = {"steps": [], "data_hashes": hashes, "cutoffs": cut.sha256()}
        (out / f"ladder-{kind}-20261222T000000Z.json").write_text(json.dumps(body))
    monkeypatch.setenv("KESTREL_MODE", "paper")
    monkeypatch.setenv("KESTREL_GCP_PROJECT_ID", "test-project")
    monkeypatch.setattr(job, "REPO", tmp_path)
    monkeypatch.setattr(job, "CONFIG", tmp_path / "config")
    monkeypatch.setattr(job, "REHEARSAL", tmp_path / "rehearsal")
    monkeypatch.setattr(job, "FORWARD_ROOT", tmp_path / "forward")
    monkeypatch.setattr(forward, "FORWARD_ROOT", tmp_path / "forward")
    monkeypatch.setattr(job, "CLOCK", clock)
    monkeypatch.setattr(job, "_series", lambda: series)
    monkeypatch.setattr(job, "_client", lambda _p: fake.client())
    return clock


def test_freeze_init_run(clock: FakeClock, capsys: pytest.CaptureFixture[str]) -> None:
    assert job.main(["freeze"]) == 0
    assert job.main(["init"]) == 0
    assert "rehearsal trials: 6" in capsys.readouterr().out
    assert job.main(["init"]) == 2  # never registers twice

    # The first forward session only supplies a previous close: nothing to forecast from.
    clock.set(datetime(2026, 12, 22, 21, 25, tzinfo=UTC))
    assert job.main(["run"]) == 0
    out = capsys.readouterr().out
    assert "issued ['base_rate', 'coin_flip']" in out
    assert "FORECASTS, NOT TRADES" in out
    assert "REHEARSAL" in out
    assert "h001_band is warming up (1 of 20 sessions)" in out

    clock.set(datetime(2026, 12, 23, 21, 25, tzinfo=UTC))
    assert job.main(["run"]) == 0
    out = capsys.readouterr().out
    assert "resolved []" in out  # final one session later
    clock.set(datetime(2026, 12, 24, 21, 25, tzinfo=UTC))
    assert job.main(["run"]) == 0
    out = capsys.readouterr().out
    assert "resolved ['2026-12-23']" in out
    assert "coin_flip / up: 1 days\n" in out
    assert "Brier" not in out
    assert job.main(["run", "--no-download"]) == 0  # rerun: nothing new
    assert "issued nothing; resolved []" in capsys.readouterr().out


def test_only_the_owner_reviewed_forecasters_are_frozen() -> None:
    """config/forecasters as frozen 2026-12-22 (DECISIONS). Any edit is a new version."""
    frozen = load_forecasters(REPO / "config")
    assert {f.forecaster_id: f.version[:12] for f in frozen} == {
        "base_rate": "a7a2c762e314",
        "coin_flip": "14a8a77ff7b5",
        "ewma": "27047aa81550",
        "h001_band": "bb4dfb4f8e91",
        "har_rv_log": "557df299849c",
        "rolling_std": "43fe0a16b742",
    }
    assert sum(len(f.targets) for f in frozen) == 14
    cuts = load_cuts(REPO / "config")
    assert all(f.vol_cut == cuts for f in frozen if "vol_high" in f.targets)
