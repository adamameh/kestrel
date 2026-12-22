"""Phase 4D known-answer tests: the promotion gates end to end, through the real
engine, on a synthetic Parquet lake (no real data, no cloud, no Alpaca).

* a planted robust edge passes every in-sample gate and the holdout;
* noise never passes, and never reaches the holdout;
* a fragile edge (one-minute drift) fails the perturbation gate;
* an edge in only one year fails the years gate;
* a copy of a promoted strategy fails the correlation gate.

Measured (seeded, reported, not tuned after the fact; also in DECISIONS.md):
planted (drift 0.002/min over minutes 20-30, noise 0.002/min, 179 sessions):
Sharpe 2.91 per session, conservative DSR 0.958 (25 trials), PBO 0.036, null
p = 1/25, holdout Sharpe 2.85 against a required 0.73. Noise: DSR ~0, null p
0.48. Fragile: perturbation cliff on the entry minute (also DSR 0.66). One-year:
1 of 6 years positive (also DSR and PBO fail).
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from tests.core.conftest import registry_config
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

from kestrel_alerts.builder import GateRecord, resolve_exec_mode
from kestrel_alerts.schema import ExecMode
from kestrel_core.approvals import ApprovalQueue, Principal, PrincipalKind
from kestrel_core.clock import FakeClock
from kestrel_core.market_calendar import MarketCalendar
from kestrel_core.registry import Registry
from kestrel_validation import promotion
from kestrel_validation.gates import (
    EvaluationBody,
    GateEntry,
    GateRefusedError,
    Status,
    gate_status,
)
from kestrel_validation.harness import run_trial

pytestmark = pytest.mark.slow

OWNER = Principal(id="owner", kind=PrincipalKind.HUMAN)


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Research:
    return prepare(tmp_path, monkeypatch)


def _evaluate(entry: Any) -> tuple[GateEntry, EvaluationBody]:
    g = promotion.evaluate_candidate(actor="research-lead", trial_seq=entry.seq,
                                     trial_hash=entry.hash)  # fmt: skip
    return g, EvaluationBody.model_validate(g.body)


def _by(ev: EvaluationBody) -> dict[str, Status]:
    return {g.name: g.status for g in ev.in_sample}


def _holdout_reads() -> int:
    reg, _ = registry()
    return sum(e.kind == "holdout_read" for e in reg.entries())


def _queue() -> ApprovalQueue:
    reg, _ = registry()
    return ApprovalQueue(Registry.from_mapping(registry_config()), reg.audit_log,
                         FakeClock(datetime(2026, 12, 21, tzinfo=UTC)),
                         approvers=["owner"])  # fmt: skip


def _alerts_view(strategy_id: str) -> GateRecord | None:
    """The wiring the executor will use (Phase 8): governance status -> alerts view."""
    st = gate_status(strategy_id)
    if st is None:
        return None
    return GateRecord.model_validate(
        st.model_dump(include={"strategy_id", "spec_hash", "run_config_hash", "harness_passed",
                               "paper_auto_enabled"}))  # fmt: skip


class _Reader:
    def get(self, strategy_id: str) -> GateRecord | None:
        return _alerts_view(strategy_id)


def test_planted_robust_edge_passes_then_paper_auto_needs_the_owner(  # noqa: PLR0915 - one story
    world: Research,
) -> None:
    write_lake(world.root, seed=PLANTED_SEED, drift=lambda _d: PLANTED_DRIFT,
               holdout_drift=PLANTED_DRIFT, sd_per_min=PLANTED_SD)  # fmt: skip
    spec = window_spec(20, 30, family_id="fam-planted", strategy_id="planted")
    entry, rep = world.full(spec, family="fam-planted")
    assert rep.errors == {}
    g, ev = _evaluate(entry)

    # Every in-sample gate passed, then the holdout was read once and passed.
    assert all(s is Status.PASS for s in _by(ev).values()), _by(ev)
    assert set(_by(ev)) == {
        "cost_model_approved", "inputs_verified", "dsr", "pbo", "cost_stress",
        "independent_trades", "monte_carlo_drawdown", "years", "random_entry_nulls",
        "null_drop_rate", "perturbation", "regimes", "correlation",
    }  # fmt: skip
    assert ev.holdout is not None
    assert ev.holdout.status is Status.PASS
    assert {x.name for x in ev.holdout.gates} == {
        "holdout_trades",
        "holdout_cost_stress",
        "holdout_sharpe",
        "holdout_drawdown",
    }
    assert ev.holdout.first_session is not None
    assert ev.holdout.first_session >= date(2025, 6, 18)
    assert ev.status is Status.PASS
    assert ev.harness_passed
    assert _holdout_reads() == 1
    # Each gate records its inputs and threshold, and the DSR used the lower count.
    dsr = next(x for x in ev.in_sample if x.name == "dsr")
    # Owner (4D): the 14 perturbation variants are one cluster with the candidate,
    # so N = 10 grid specs + the candidate = 11 (the weekly cap still saw 25 keys).
    assert dsr.inputs["family_trials"] == dsr.inputs["global_trials"] == 11
    reg, _ = registry()
    assert reg.key_count("fam-planted") == 25
    # PBO re-ran EVERY spec the family recorded (grid, candidate, perturbations).
    pbo_g = next(x for x in ev.in_sample if x.name == "pbo")
    # (flat replays, i.e. specs that never trade on this window, are excluded)
    n_flat = pbo_g.inputs["n_flat_excluded"]
    assert isinstance(n_flat, int)
    assert pbo_g.inputs["n_variants"] == 25 - n_flat
    assert pbo_g.inputs["n_variants"] >= 8
    assert dsr.threshold == 0.95
    assert ev.config is not None
    assert ev.config["approved_by"] == "owner"
    assert len(ev.sessions) == len(ev.returns) == 179

    # Passing starts the shadow clock; it does NOT enable PAPER_AUTO.
    st = gate_status("planted")
    assert st is not None
    assert st.harness_passed
    assert st.shadow_start == MarketCalendar.exchange_date(g.timestamp)
    assert st.paper_auto_enabled is False
    mode, why = resolve_exec_mode("planted", ExecMode.PAPER_AUTO, _Reader(), spec.spec_hash(),
                                  st.run_config_hash)  # fmt: skip
    assert mode is ExecMode.ALERT_ONLY
    assert why is not None
    assert "not enabled" in why

    # The owner's single-use approval, bound to this spec hash.
    q = _queue()
    run = st.run_config_hash
    payload = {"strategy_id": "planted", "spec_hash": spec.spec_hash(), "run_config_hash": run}
    req = q.submit(requested_by="research-lead", action=promotion.PAPER_AUTO_ENABLE,
                   payload=payload, reason="fixture: start paper shadow")  # fmt: skip
    q.decide(req.id, approver=OWNER, approve=True)
    promotion.enable_paper_auto(actor="research-lead", approvals=q, approval_id=req.id,
                                **payload)  # fmt: skip
    assert _alerts_view("planted") is not None
    mode, _ = resolve_exec_mode("planted", ExecMode.PAPER_AUTO, _Reader(), spec.spec_hash(), run)
    assert mode is ExecMode.PAPER_AUTO
    other = window_spec(20, 31, family_id="fam-planted", strategy_id="planted").spec_hash()
    mode, _ = resolve_exec_mode("planted", ExecMode.PAPER_AUTO, _Reader(), other, run)
    assert mode is ExecMode.ALERT_ONLY  # a changed spec is not the enabled one
    with pytest.raises(GateRefusedError):  # single use
        promotion.enable_paper_auto(actor="research-lead", approvals=q, approval_id=req.id,
                                    **payload)  # fmt: skip

    # A copy of the promoted strategy in another family fails the correlation gate
    # (it needs no robustness evidence to be judged on correlation).
    reg, _ = registry()
    register(reg, "fam-copy")
    copy = window_spec(20, 30, family_id="fam-copy", strategy_id="copy")
    run_trial(**world.inputs(copy), stress=1)
    _, cev = _evaluate(world.candidate_entry(copy))
    corr = next(x for x in cev.in_sample if x.name == "correlation")
    assert corr.status is Status.FAIL
    assert isinstance(corr.value, dict)
    assert corr.value["planted"] > 0.99  # type: ignore[operator]
    assert cev.status is Status.FAIL
    assert cev.holdout is None
    assert _holdout_reads() == 1

    # Revoking clears the pass and the PAPER_AUTO enablement.
    promotion.revoke_gate(actor="owner", strategy_id="planted", reason="fixture")
    st = gate_status("planted")
    assert st is not None
    assert not st.harness_passed
    assert not st.paper_auto_enabled
    mode, _ = resolve_exec_mode("planted", ExecMode.PAPER_AUTO, _Reader(), spec.spec_hash())
    assert mode is ExecMode.ALERT_ONLY


@pytest.mark.parametrize("seed", [2, 5])
def test_noise_never_passes_and_never_reads_the_holdout(world: Research, seed: int) -> None:
    write_lake(world.root, seed=seed, drift=lambda _d: 0.0, holdout_drift=0.0,
               sd_per_min=0.002)  # fmt: skip
    spec = window_spec(20, 30, family_id="fam-noise", strategy_id="noise")
    entry, _ = world.full(spec, family="fam-noise")
    _, ev = _evaluate(entry)
    by = _by(ev)
    assert ev.status is not Status.PASS
    assert by["dsr"] is Status.FAIL
    assert by["random_entry_nulls"] is not Status.PASS
    assert ev.holdout is None
    assert _holdout_reads() == 0
    st = gate_status("noise")
    assert st is not None
    assert not st.harness_passed


def test_fragile_edge_fails_the_perturbation_gate(world: Research) -> None:
    write_lake(world.root, seed=3, drift=lambda _d: 0.012, holdout_drift=0.012,
               drift_from=25, drift_to=26, sd_per_min=0.002)  # fmt: skip
    spec = window_spec(25, 26, family_id="fam-fragile", strategy_id="fragile")
    entry, _ = world.full(spec, family="fam-fragile")
    _, ev = _evaluate(entry)
    by = _by(ev)
    assert by["perturbation"] is Status.FAIL
    assert by["random_entry_nulls"] is Status.PASS  # it does beat random entries
    assert by["years"] is Status.PASS
    pert = next(x for x in ev.in_sample if x.name == "perturbation")
    assert "entry.all_of[0].right.value" in pert.inputs["cliff_params"]  # type: ignore[operator]
    assert ev.status is Status.FAIL
    assert ev.holdout is None


def test_one_year_edge_fails_the_years_gate(world: Research) -> None:
    write_lake(world.root, seed=4, drift=lambda d: 0.004 if d.year == 2021 else 0.0,
               holdout_drift=0.002, sd_per_min=0.002)  # fmt: skip
    spec = window_spec(20, 30, family_id="fam-oneyear", strategy_id="oneyear")
    entry, _ = world.full(spec, family="fam-oneyear")
    _, ev = _evaluate(entry)
    years = next(x for x in ev.in_sample if x.name == "years")
    assert years.status is Status.FAIL
    assert years.inputs["n_full_years"] == 6
    by_year = years.inputs["by_year"]
    assert isinstance(by_year, dict)
    assert max(by_year, key=lambda y: by_year[y]) == "2021"  # type: ignore[arg-type,return-value]
    assert "positive years" in years.detail
    assert ev.status is Status.FAIL
    assert ev.holdout is None


def test_planted_edge_passes_on_the_sparser_world_where_unclustered_dsr_failed(
    world: Research,
) -> None:
    """Owner (4D): with perturbation variants clustered, the SAME planted edge
    passes at one session a month (~90 in-sample sessions), where counting each
    variant as a separate trial gave a DSR of 0.61-0.92 and failed."""
    write_lake(world.root, seed=PLANTED_SEED, drift=lambda _d: PLANTED_DRIFT,
               holdout_drift=PLANTED_DRIFT, sd_per_min=PLANTED_SD, per_month=1)  # fmt: skip
    spec = window_spec(20, 30, family_id="fam-sparse", strategy_id="sparse")
    entry, rep = world.full(spec, family="fam-sparse")
    assert rep.errors == {}
    _, ev = _evaluate(entry)
    by = {g.name: g for g in ev.in_sample}
    assert len(ev.sessions) < 100
    assert by["dsr"].status is Status.PASS, by["dsr"]
    assert by["dsr"].inputs["family_trials"] == 11
    assert ev.status is Status.PASS, {g.name: g.status for g in ev.in_sample}
