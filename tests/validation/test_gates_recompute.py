"""Phase 4E (owner, pre-Phase-5): the gate job recomputes null, bootstrap and regime
evidence from the recorded seed/settings and the replayed candidate, and never
trusts the recorded summary.

Each test lets research record FORGED evidence (the research-side function is
patched to return a flattering result; the gate job's own copy is untouched) and
proves the gate FAILS on the mismatch. A recomputation that cannot run is
CANNOT_EVALUATE. The untampered planted edge still passes (known-answer tests).
"""

from __future__ import annotations

import dataclasses
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from tests.validation.gate_world import (
    PLANTED_DRIFT,
    PLANTED_SD,
    PLANTED_SEED,
    Research,
    prepare,
    write_lake,
)
from tests.validation.helpers import register, registry
from tests.validation.synth import window_spec

from kestrel_validation import harness, promotion, recompute, robustness, trials
from kestrel_validation.bootstrap import Dist
from kestrel_validation.gates import EvaluationBody, GateResult, Status
from kestrel_validation.null import NullResult

pytestmark = pytest.mark.slow


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Research:
    w = prepare(tmp_path, monkeypatch)
    write_lake(w.root, seed=PLANTED_SEED, drift=lambda _d: PLANTED_DRIFT,
               holdout_drift=PLANTED_DRIFT, sd_per_min=PLANTED_SD)  # fmt: skip
    return w


def _evaluate(world: Research, monkeypatch: pytest.MonkeyPatch,
              forge: dict[tuple[ModuleType, str], Any]) -> EvaluationBody:  # fmt: skip
    """Research records evidence with ``forge`` patches applied; they are undone
    before the gate job runs."""
    spec = window_spec(20, 30, family_id="fam-forge", strategy_id="forge")
    with monkeypatch.context() as m:
        for (mod, name), fn in forge.items():
            m.setattr(mod, name, fn)
        entry, rep = world.full(spec, family="fam-forge", grid=False)
    assert rep.errors == {}
    g = promotion.evaluate_candidate(actor="governance", trial_seq=entry.seq,
                                     trial_hash=entry.hash)  # fmt: skip
    return EvaluationBody.model_validate(g.body)


def _gate(ev: EvaluationBody, name: str) -> GateResult:
    return next(g for g in ev.in_sample if g.name == name)


def _no_holdout_read(ev: EvaluationBody) -> None:
    reg, _ = registry()
    assert ev.status is not Status.PASS
    assert ev.holdout is None
    assert not any(e.kind == "holdout_read" for e in reg.entries())


def test_forged_bootstrap_summary_fails(world: Research, monkeypatch: pytest.MonkeyPatch) -> None:
    real = robustness.block_bootstrap  # type: ignore[attr-defined]

    def rosy(returns: Any, settings: Any) -> Any:
        return tuple(dataclasses.replace(b, max_drawdown=Dist(0.0, 0.0, 0.001, 0.0))
                     for b in real(returns, settings))  # fmt: skip

    ev = _evaluate(world, monkeypatch, {(robustness, "block_bootstrap"): rosy})
    g = _gate(ev, "monte_carlo_drawdown")
    assert g.status is Status.FAIL
    assert "differs from the gate job's recomputation" in g.detail
    _no_holdout_read(ev)


def test_forged_null_summary_fails(world: Research, monkeypatch: pytest.MonkeyPatch) -> None:
    real = harness.simulate_nulls  # type: ignore[attr-defined]

    def weak_nulls(*a: Any, **k: Any) -> NullResult:
        r = real(*a, **k)
        return dataclasses.replace(r, null_sharpes=tuple(-9.0 for _ in r.null_sharpes))

    ev = _evaluate(world, monkeypatch, {(harness, "simulate_nulls"): weak_nulls})
    for name in ("random_entry_nulls", "null_drop_rate"):
        g = _gate(ev, name)
        assert g.status is Status.FAIL, name
        assert "differs from the gate job's recomputation" in g.detail
    _no_holdout_read(ev)


def test_forged_regime_slices_fail(world: Research, monkeypatch: pytest.MonkeyPatch) -> None:
    real = robustness.regime_slices  # type: ignore[attr-defined]

    def calm(*a: Any, **k: Any) -> Any:
        return tuple(s.model_copy(update={"max_drawdown": 0.0}) for s in real(*a, **k))

    ev = _evaluate(world, monkeypatch, {(robustness, "regime_slices"): calm})
    g = _gate(ev, "regimes")
    assert g.status is Status.FAIL
    assert "differs from the gate job's recomputation" in g.detail
    _no_holdout_read(ev)


def test_recomputation_error_is_cannot_evaluate(
    world: Research, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("boom")

    # Research records honest evidence; the gate job's recomputation then breaks.
    monkeypatch.setattr(recompute, "block_bootstrap", broken)
    ev = _evaluate(world, monkeypatch, {})
    g = _gate(ev, "monte_carlo_drawdown")
    assert g.status is Status.CANNOT_EVALUATE
    assert "recomputation failed" in g.detail
    assert ev.status is not Status.PASS


def test_only_promotion_imports_recompute() -> None:
    src = Path(__file__).resolve().parents[2] / "packages"
    users = sorted(
        str(p.relative_to(src)) for p in src.rglob("*.py")
        if "kestrel_validation.recompute" in p.read_text() and p.name != "recompute.py"
    )  # fmt: skip
    assert users == ["kestrel_validation/src/kestrel_validation/promotion.py"]


def test_a_seed_governance_did_not_pick_fails(world: Research) -> None:
    """Seed shopping (review, owner 4E): a suite run with any seed other than the
    governance seed of the candidate is not governance's run, so the nulls and
    bootstrap gates FAIL even though the summary matches that seed."""
    spec = window_spec(20, 30, family_id="fam-seed", strategy_id="seed")
    register(trials.governance_registry(), "fam-seed")
    harness.run_trial(**world.inputs(spec), stress=1)
    settings = robustness.RobustnessSettings(seed=12345, n_nulls=24, bootstrap_paths=200)
    rep = world.robustness(spec, settings=settings)  # a self-seeded suite
    assert rep.errors == {}
    entry = world.candidate_entry(spec)
    g = promotion.evaluate_candidate(actor="governance", trial_seq=entry.seq,
                                     trial_hash=entry.hash)  # fmt: skip
    ev = EvaluationBody.model_validate(g.body)
    for name in ("monte_carlo_drawdown", "random_entry_nulls"):
        gate = _gate(ev, name)
        assert gate.status is Status.FAIL, (name, gate.detail)
        assert "governance seed" in gate.detail
    _no_holdout_read(ev)
