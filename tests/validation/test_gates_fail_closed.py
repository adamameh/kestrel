"""Phase 4D: the gate job fails closed (cheap worlds: one trial, no robustness run).

Missing or invalid config, a trial on unapproved costs, data that is not the
lake's, a missing robustness run, a refused holdout read and a request for a
candidate that is not in the ledger: none can pass, and each is recorded or
refused with an audit entry.
"""

from __future__ import annotations

import json
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.backtester.helpers import zero_costs
from tests.validation.gate_world import Research, prepare, write_lake
from tests.validation.helpers import register, registry
from tests.validation.synth import window_spec

from kestrel_validation import gates, promotion
from kestrel_validation.gates import (
    HOLDOUT_GATES,
    IN_SAMPLE_GATES,
    EvaluationBody,
    GateConfig,
    GateRefusedError,
    GateResult,
    HoldoutResult,
    Status,
    _governance_gate_store,
    gate_status,
    load_gate_config,
)
from kestrel_validation.harness import run_trial
from kestrel_validation.promotion import open_holdout
from kestrel_validation.trials import TrialBody

FAM = "fam-cheap"


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Research:
    w = prepare(tmp_path, monkeypatch)
    write_lake(w.root, seed=7, drift=lambda _d: 0.002, holdout_drift=0.002, sd_per_min=0.002)
    reg, _ = registry()
    register(reg, FAM)
    return w


def _spec(sid: str = "cheap") -> Any:
    return window_spec(20, 30, family_id=FAM, strategy_id=sid)


def _one_trial(w: Research, **over: Any) -> Any:
    spec = _spec()
    run_trial(**{**w.inputs(spec), **over}, stress=1)
    return w.candidate_entry(spec)


def _eval(entry: Any) -> EvaluationBody:
    g = promotion.evaluate_candidate(actor="research-lead", trial_seq=entry.seq,
                                     trial_hash=entry.hash)  # fmt: skip
    return EvaluationBody.model_validate(g.body)


def _gate(ev: EvaluationBody, name: str) -> GateResult:
    return next(g for g in ev.in_sample if g.name == name)


def test_missing_config_cannot_evaluate(world: Research, gate_paths: Path) -> None:
    gate_paths.unlink()
    ev = _eval(_one_trial(world))
    assert _gate(ev, "config").status is Status.CANNOT_EVALUATE
    assert ev.status is Status.CANNOT_EVALUATE
    assert ev.config is None
    assert "no gate config" in ev.config_problem
    assert ev.holdout is None


@pytest.mark.parametrize("change", ["drop_key", "extra_key", "bad_value"])
def test_invalid_config_cannot_evaluate(world: Research, gate_paths: Path, change: str) -> None:
    data = json.loads(gate_paths.read_text())
    if change == "drop_key":
        data.pop("null_drop_rate_max")
    elif change == "extra_key":
        data["dsr_min_typo"] = 0.5
    else:
        data["pbo_blocks"] = 7  # must be even
    gate_paths.write_text(json.dumps(data))
    cfg, why = load_gate_config()
    assert cfg is None
    assert "invalid" in why
    ev = _eval(_one_trial(world))
    assert ev.status is Status.CANNOT_EVALUATE


def test_trial_on_unapproved_costs_fails(world: Research) -> None:
    ev = _eval(_one_trial(world, costs=zero_costs(["QQQ"])))
    g = _gate(ev, "cost_model_approved")
    assert g.status is Status.FAIL
    assert "approved cost model" in g.detail
    assert ev.status is Status.FAIL
    assert [x.name for x in ev.in_sample] == ["cost_model_approved"]  # nothing else ran


def test_unapproved_cost_file_cannot_evaluate(world: Research) -> None:
    entry = _one_trial(world)
    data = json.loads(promotion.COSTS_PATH.read_text())
    data["approved_by"] = None
    promotion.COSTS_PATH.write_text(json.dumps(data))
    ev = _eval(entry)
    assert _gate(ev, "cost_model_approved").status is Status.CANNOT_EVALUATE


def test_data_that_is_not_the_lakes_fails_inputs_verified(world: Research) -> None:
    """A caller who ran the trial on doctored bars cannot get them judged: the gate
    reloads the lake and the replay does not reproduce the recorded trial."""
    spec = _spec()
    inp = world.inputs(spec)
    bars = list(inp["bars_1m"]["QQQ"])
    b = bars[100]
    up = b.close + Decimal("0.01")
    bars[100] = replace(b, close=up, high=max(b.high, up))
    run_trial(**{**inp, "bars_1m": {"QQQ": bars}}, stress=1)
    ev = _eval(world.candidate_entry(spec))
    g = _gate(ev, "inputs_verified")
    assert g.status is Status.FAIL
    assert "data hash" in g.detail
    assert ev.status is Status.FAIL


def test_missing_robustness_evidence_never_passes(world: Research) -> None:
    ev = _eval(_one_trial(world))
    for name in ("monte_carlo_drawdown", "random_entry_nulls", "null_drop_rate",
                 "perturbation", "regimes", "cost_stress"):  # fmt: skip
        assert _gate(ev, name).status is Status.CANNOT_EVALUATE, name
    assert _gate(ev, "inputs_verified").status is Status.PASS
    assert ev.status is not Status.PASS
    assert ev.holdout is None


def test_unknown_or_unfit_candidate_is_refused_and_audited(world: Research) -> None:
    entry = _one_trial(world)
    store = _governance_gate_store()
    with pytest.raises(GateRefusedError, match="no such entry"):
        promotion.evaluate_candidate(actor="research-lead", trial_seq=entry.seq,
                                     trial_hash="0" * 64)  # fmt: skip
    with pytest.raises(GateRefusedError, match="no such entry"):
        promotion.evaluate_candidate(actor="research-lead", trial_seq=999, trial_hash=entry.hash)
    reg, _ = registry()
    fam = next(e for e in reg.entries() if e.kind == "family")
    with pytest.raises(GateRefusedError, match="not a trial"):
        promotion.evaluate_candidate(actor="research-lead", trial_seq=fam.seq,
                                     trial_hash=fam.hash)  # fmt: skip
    spec = _spec()
    run_trial(**world.inputs(spec), stress=2)
    two = [e for e in reg.entries() if e.kind == "trial" and e.body.get("stress") == 2][-1]
    with pytest.raises(GateRefusedError, match="stress-1"):
        promotion.evaluate_candidate(actor="research-lead", trial_seq=two.seq,
                                     trial_hash=two.hash)  # fmt: skip
    refused = [e for e in store.audit_log.entries() if e.outcome.startswith("refused")]
    assert len(refused) == 4
    assert store.entries() == []  # nothing recorded for a non-candidate


def _passing_record(body: TrialBody, entry: Any) -> EvaluationBody:
    ins = tuple(GateResult(name=n, status=Status.PASS) for n in sorted(IN_SAMPLE_GATES))
    hold = tuple(GateResult(name=n, status=Status.PASS) for n in sorted(HOLDOUT_GATES))
    return EvaluationBody(
        strategy_id=body.strategy_id, family_id=body.family_id, spec_hash=body.spec_hash,
        candidate_hash="a" * 64, trial_seq=entry.seq, trial_hash=entry.hash,
        data_hash=body.data_hash, cost_hash=body.cost_hash, run_hash=body.key[3],
            run_config_hash="9" * 64,
        trial_git_sha="t", evaluator_git_sha="t", registry_head="0" * 64,
        in_sample=ins, in_sample_status=Status.PASS,
        holdout=HoldoutResult(status=Status.PASS, gates=hold),
        status=Status.PASS,
    )  # fmt: skip


def test_active_pass_blocks_re_evaluation_until_revoked(world: Research) -> None:
    entry = _one_trial(world)
    body = TrialBody.model_validate(entry.body)
    store = _governance_gate_store()
    store.append(actor="governance-fixture", kind="evaluation", body=_passing_record(body, entry))
    with pytest.raises(GateRefusedError, match="active pass"):
        promotion.evaluate_candidate(actor="research-lead", trial_seq=entry.seq,
                                     trial_hash=entry.hash)  # fmt: skip
    promotion.revoke_gate(actor="owner", strategy_id="cheap", reason="fixture")
    ev = _eval(entry)  # allowed again (and not a pass: no robustness evidence)
    assert ev.status is not Status.PASS
    st = gate_status("cheap")
    assert st is not None
    assert not st.harness_passed


def test_a_refused_holdout_read_is_cannot_evaluate(world: Research) -> None:
    """The family already used its holdout read: the job records CANNOT_EVALUATE
    and reads nothing."""
    entry = _one_trial(world)
    body = TrialBody.model_validate(entry.body)
    spec = _spec()
    with open_holdout(actor="research-lead", spec=spec, lake_root=promotion.LAKE_ROOT):
        pass
    cfg, _ = load_gate_config()
    assert isinstance(cfg, GateConfig)
    inp = promotion._Inputs(spec, body, world.inputs(spec)["costs"])
    reg, _ = registry()
    res = promotion._holdout(actor="research-lead", reg=reg, spec=spec, body=body, cfg=cfg,
                             inp=inp)  # fmt: skip
    assert res.status is Status.CANNOT_EVALUATE
    assert "already read the holdout" in res.detail
    assert res.gates == ()
    assert sum(e.kind == "holdout_read" for e in reg.entries()) == 1


def test_gate_ledger_lives_only_where_governance_put_it(world: Research) -> None:
    _eval(_one_trial(world))
    assert (gates.GATES_DIR / "gates.jsonl").exists()
    assert (gates.GATES_DIR / "audit.jsonl").exists()
