"""Running scores are never computed for, written to or posted from the scoreboard."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from scripts.forecast_render import digest_lines
from tests.validation import test_forecast_cloud as h
from tests.validation.forecast_cloud_history import after, steps
from tests.validation.forecast_world import DAYS, World
from tests.validation.test_forecast_scorer import _live, _short_plan

from kestrel_validation import forecast_scorer
from kestrel_validation.forecast_daily import DailyReport
from kestrel_validation.forecast_scorer import record_checkpoints, resolve_due

c = h.c  # the fixture
LOSSES = ("qlike", "brier", "log_loss", "squared_error")
WORDS = re.compile(r"brier|qlike|mse|log loss|hit|\d\.\d", re.IGNORECASE)


def _thirty_days() -> World:
    w = World()
    _short_plan(w)
    _live(w, 31)
    w.at(DAYS[31], 5)
    resolve_due(w.ledger, w.cal, w.inputs, w.clock.now(), actor="t")
    return w


def _forbid(monkeypatch: pytest.MonkeyPatch) -> None:
    def never(*_a: Any, **_k: Any) -> float:
        raise AssertionError("a running score was computed")

    for name in LOSSES:
        monkeypatch.setattr(forecast_scorer, name, never)


def test_between_checkpoints_only_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    w = _thirty_days()
    _forbid(monkeypatch)
    rep = DailyReport(session=None)
    text = "\n".join(digest_lines(w.ledger, rep, w.clock.now(), counted=True))
    assert "Scores are shown only at checkpoints" in text
    assert re.search(r"/ up: \d\d days", text)
    assert "n/a (no checkpoint yet)" in text
    assert "ledger chain ok" in text
    assert not WORDS.search(text)


def test_at_a_checkpoint_the_recorded_verdict_and_nothing_newer() -> None:
    w = _thirty_days()
    (done,) = record_checkpoints(w.ledger, actor="t")
    text = "\n".join(digest_lines(w.ledger, DailyReport(None), w.clock.now(), counted=True))
    word = "yes" if done.beats_baseline else "no"
    assert f"beats baseline: {word} at day {done.days} (mean loss {done.result.mean:+.4f}" in text


def test_the_official_scoreboard_and_post_hold_no_score(
    c: h.Cloud, capsys: pytest.CaptureFixture[str]
) -> None:
    after(c, 3)
    steps(c, h.D4, (20, "ingest"), (23, "govern"), (26, "forecast"), (33, "govern"),
          (63, "govern"), (69, "digest"))  # fmt: skip
    assert len(c.of("resolution")) == 1  # something could have been scored
    board = json.loads(c.forward.data[f"scoreboard/{h.D4}.json"])
    assert board["scores"] == "hidden"
    assert not WORDS.search(board["text"])
    assert "2 forecasts in the ledger, 0 missed" in board["text"]
    assert len(c.posts) == 1
    assert not WORDS.search(c.posts[0])
    logged = capsys.readouterr().out.lower()
    assert not any(x in logged for x in ("brier", "qlike", "mse"))


def test_a_scoreboard_from_an_older_image_is_not_posted(
    c: h.Cloud, capsys: pytest.CaptureFixture[str]
) -> None:
    after(c, 1)
    old = {"day": str(h.D1), "text": "ewma / rv: 1 days | QLIKE 0.2500"}
    c.forward.data[f"scoreboard/{h.D1}.json"] = json.dumps(old).encode()
    assert c.run("digest") == 0
    assert c.run("digest", "--dry-run-post") == 2
    assert c.posts == []
    assert "0.2500" not in capsys.readouterr().out
