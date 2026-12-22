"""Phase 4C: the weekly trial cap (owner: 200/week global, 50/week per family;
no cap file = no runs)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from tests.backtester.helpers import HYP
from tests.validation.helpers import World, register, registry
from tests.validation.synth import window_spec

from kestrel_core.clock import FakeClock
from kestrel_core.strategy_spec import Hypothesis
from kestrel_validation import trials
from kestrel_validation.local_audit import JsonlAuditLog
from kestrel_validation.trials import (
    InMemoryLedgerStore,
    RegistryRefusedError,
    TrialBody,
    TrialCap,
    TrialRegistry,
    load_trial_cap,
)

REAL_CAP = Path(__file__).resolve().parents[2] / "config" / "governance" / "trial_cap.json"


def _cap(path: Path, glob: int, fam: int) -> None:
    path.write_text(json.dumps({"weekly_global": glob, "weekly_per_family": fam,
                                "approved_by": "test", "set_on": "2026-12-21"}))  # fmt: skip


def _body(i: int, family: str = "synthetic-open-drift", *, status: str = "ok") -> TrialBody:
    spec = window_spec(1, 2 + i, family_id=family, strategy_id=f"cap-{i}")
    return TrialBody.model_validate({
        "family_id": family, "strategy_id": spec.strategy_id, "spec_hash": spec.spec_hash(),
        "spec": json.loads(spec.canonical_json()), "run": {"w": 1}, "stress": 1,
        "git_sha": "sha", "config_hash": "c", "cost_hash": "k", "data_hash": "d",
        "status": status, "error": "Boom: x" if status == "error" else None,
        "metrics": None,
    })  # fmt: skip


def _fake_registry(tmp_path: Path, cap: TrialCap | None, clock: FakeClock) -> TrialRegistry:
    reg = TrialRegistry(InMemoryLedgerStore(), clock, JsonlAuditLog(tmp_path / "a.jsonl", clock),
                        cap)  # fmt: skip
    for fam in ("synthetic-open-drift", "other-family"):
        reg.register_family(actor="r", family_id=fam, hypothesis=Hypothesis.model_validate(HYP))
    return reg


def _tcap(glob: int, fam: int) -> TrialCap:
    return TrialCap(weekly_global=glob, weekly_per_family=fam, approved_by="t",
                    set_on=datetime(2026, 12, 21, tzinfo=UTC).date())  # fmt: skip


def test_owner_cap_file_is_200_global_50_per_family() -> None:
    cap, why = load_trial_cap(REAL_CAP)
    assert why == ""
    assert cap is not None
    assert (cap.weekly_global, cap.weekly_per_family, cap.approved_by) == (200, 50, "adam")


@pytest.mark.parametrize("content", [None, "{}", '{"weekly_global": 0, "weekly_per_family": 5}'])
def test_missing_or_invalid_cap_means_no_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    path = tmp_path / "missing.json"
    if content is not None:
        path.write_text(content)
    monkeypatch.setattr(trials, "CAP_PATH", path)
    reg, audit = registry()
    register(reg)
    w = World(1, 5, drift=0.0)
    with pytest.raises(RegistryRefusedError, match="trial cap"):
        w.trial(window_spec(20, 30))
    assert reg.trials() == []
    assert audit.entries()[-1].outcome.startswith("refused: ")
    assert "trial cap" in audit.entries()[-1].outcome
    usage = reg.weekly_usage("synthetic-open-drift")
    assert usage.global_cap is None
    assert usage.remaining() == 0


def test_run_trial_refuses_before_the_backtest_and_audits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cap(tmp_path / "cap.json", 2, 2)
    monkeypatch.setattr(trials, "CAP_PATH", tmp_path / "cap.json")
    reg, audit = registry()
    register(reg)
    w = World(1, 5, drift=0.0)
    w.trial(window_spec(20, 30))
    w.trial(window_spec(21, 30))
    ran: list[Any] = []
    import kestrel_validation.harness as h  # noqa: PLC0415 - patch target

    monkeypatch.setattr(h, "run_backtest", lambda *_, **__: ran.append(1))
    with pytest.raises(RegistryRefusedError, match=r"global 2/2"):
        w.trial(window_spec(22, 30))
    assert ran == []  # refused before any backtest
    assert len(reg.trials()) == 2
    assert audit.entries()[-1].action == "harness.run_trial"


def test_cost_stress_rerun_of_a_recorded_key_is_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cap(tmp_path / "cap.json", 1, 1)
    monkeypatch.setattr(trials, "CAP_PATH", tmp_path / "cap.json")
    reg, _ = registry()
    register(reg)
    w = World(1, 5, drift=0.0)
    s = window_spec(20, 30)
    w.trial(s)
    w.trial(s, stress=2)
    w.trial(s, stress=3)
    assert reg.trial_count() == 1
    with pytest.raises(RegistryRefusedError):
        w.trial(window_spec(21, 30))


def test_per_family_and_global_limits_both_apply(tmp_path: Path) -> None:
    reg = _fake_registry(tmp_path, _tcap(3, 2), FakeClock(datetime(2026, 12, 21, tzinfo=UTC)))
    reg.record_trial(actor="r", body=_body(0))
    reg.record_trial(actor="r", body=_body(1))
    with pytest.raises(RegistryRefusedError, match="family synthetic-open-drift 2/2"):
        reg.record_trial(actor="r", body=_body(2))
    reg.record_trial(actor="r", body=_body(3, "other-family"))
    with pytest.raises(RegistryRefusedError, match="global 3/3"):
        reg.record_trial(actor="r", body=_body(4, "other-family"))


def test_errors_count_and_the_iso_week_resets(tmp_path: Path) -> None:
    clock = FakeClock(datetime(2026, 12, 27, 23, 59, tzinfo=UTC))  # Sunday, ISO week 52
    reg = _fake_registry(tmp_path, _tcap(10, 1), clock)
    reg.record_trial(actor="r", body=_body(0, status="error"))
    with pytest.raises(RegistryRefusedError):
        reg.record_trial(actor="r", body=_body(1))
    clock.advance(timedelta(minutes=2))  # Monday 00:01 UTC: ISO week 53
    reg.record_trial(actor="r", body=_body(1))
    assert reg.weekly_usage("synthetic-open-drift").family_used == 1


def test_cap_refusal_counts_only_new_keys_for_a_sweep(tmp_path: Path) -> None:
    reg = _fake_registry(tmp_path, _tcap(10, 3), FakeClock(datetime(2026, 12, 21, tzinfo=UTC)))
    reg.record_trial(actor="r", body=_body(0))
    old = _body(0).key
    new = [_body(i).key for i in (1, 2, 3)]
    assert reg.cap_refusal("synthetic-open-drift", [old, *new[:2]]) is None
    assert "3 new requested" in (reg.cap_refusal("synthetic-open-drift", new) or "")
