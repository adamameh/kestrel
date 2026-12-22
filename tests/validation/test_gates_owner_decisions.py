"""Phase 4D owner decisions (second round): DSR clusters, PBO over every family
spec with an 8-variant floor, run-config binding and the 30-day approval expiry.

Synthetic data only; the planted-edge-at-~90-sessions check is in
test_gates_known_answers.py.
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from tests.backtester.helpers import risk
from tests.core.conftest import registry_config
from tests.validation.conftest import TEST_GATES
from tests.validation.helpers import World, register, registry
from tests.validation.synth import window_spec
from tests.validation.test_gates_ledger import _ev

from kestrel_core.approvals import ApprovalQueue, Principal, PrincipalKind
from kestrel_core.clock import FakeClock
from kestrel_core.registry import Registry
from kestrel_core.run_config import run_config_hash
from kestrel_core.strategy_spec import StrategySpec
from kestrel_validation import gate_checks as gc
from kestrel_validation import promotion
from kestrel_validation.gates import (
    GateConfig,
    GateRefusedError,
    PaperAutoBody,
    Status,
    _governance_gate_store,
)
from kestrel_validation.perturb import perturbations
from kestrel_validation.trials import RegistryRefusedError

OWNER = Principal(id="owner", kind=PrincipalKind.HUMAN)
SPEC = "b" * 64  # matches test_gates_ledger._ev
RUN = "9" * 64
T0 = datetime(2026, 12, 21, tzinfo=UTC)


# ---- 1. DSR clusters ---------------------------------------------------------


def _world() -> World:
    return World(3, 30, drift=0.0005)


def _variant(parent_family: str = "fam") -> tuple[StrategySpec, StrategySpec]:
    parent = window_spec(20, 30, family_id=parent_family, strategy_id="parent")
    v = next(p.spec for p in perturbations(parent) if p.spec is not None)
    return parent, v


def test_verified_variants_join_their_parents_cluster_but_still_hit_the_cap() -> None:
    reg, _ = registry()
    register(reg, "fam")
    w = _world()
    parent, v = _variant()
    w.trial(parent)
    w.trial(v, perturbation_of=parent.spec_hash())
    assert reg.key_count("fam") == 2
    assert reg.trial_count("fam") == 1
    # One Sharpe per cluster: the parent's, not the best variant's.
    assert len(reg.trial_sharpes("fam")) == 1


def test_an_independently_proposed_spec_stays_a_separate_trial() -> None:
    reg, _ = registry()
    register(reg, "fam")
    w = _world()
    parent, v = _variant()
    w.trial(parent)
    w.trial(v)  # same spec, proposed on its own
    assert reg.trial_count("fam") == 2


def test_a_spec_recorded_both_ways_is_not_folded_away() -> None:
    """If research ran the same variant once as a proposal, it stays separate even
    after a later perturbation run claims it (no folding a real trial away)."""
    reg, _ = registry()
    register(reg, "fam")
    w = _world()
    parent, v = _variant()
    w.trial(parent)
    w.trial(v)
    w.trial(v, stress=2, perturbation_of=parent.spec_hash())
    assert reg.trial_count("fam") == 2


def test_a_claimed_parent_must_exist_on_the_same_run() -> None:
    reg, _ = registry()
    register(reg, "fam")
    w = _world()
    _, v = _variant()
    with pytest.raises(RegistryRefusedError, match="claimed parent"):
        w.trial(v, perturbation_of="b" * 64)
    assert reg.key_count("fam") == 0


def test_an_unrelated_spec_cannot_claim_a_parent() -> None:
    reg, _ = registry()
    register(reg, "fam")
    w = _world()
    parent, _ = _variant()
    w.trial(parent)
    other = window_spec(1, 9, family_id="fam", strategy_id="other")
    with pytest.raises(RegistryRefusedError, match="not a perturbation"):
        w.trial(other, perturbation_of=parent.spec_hash())
    assert reg.trial_count("fam") == 1


def test_a_parent_from_another_run_window_is_refused() -> None:
    reg, _ = registry()
    register(reg, "fam")
    parent, v = _variant()
    World(3, 30, drift=0.0005).trial(parent)
    shorter = World(3, 25, drift=0.0005)
    with pytest.raises(RegistryRefusedError, match="claimed parent"):
        shorter.trial(v, perturbation_of=parent.spec_hash())


# ---- 3. PBO floor -----------------------------------------------------------


def _cfg(**over: object) -> GateConfig:
    return GateConfig.model_validate({**TEST_GATES, **over})


def test_pbo_with_fewer_than_the_owner_floor_is_cannot_evaluate() -> None:
    rets = tuple(0.001 * ((i % 7) - 3) for i in range(40))
    variants = {f"{i:064x}": tuple(r + 0.0001 * i for r in rets) for i in range(7)}
    g = gc.gate_pbo(variants, _cfg())
    assert g.status is Status.CANNOT_EVALUATE
    assert "< 8" in (g.detail or "")


def test_owner_config_sets_the_pbo_floor_at_eight() -> None:
    assert _cfg().pbo_min_variants == 8
    with pytest.raises(ValueError, match="integer"):
        _cfg(pbo_min_variants=True)


# ---- 4. Run-config binding -------------------------------------------------


def _rch(**over: object) -> str:
    kw: dict[str, object] = {
        "risk_fraction": Decimal("0.005"),
        "risk": risk(("QQQ",)),
        "max_gross_leverage": Decimal(1),
        "cost_hash": "c" * 64,
    }
    kw.update(over)
    return run_config_hash(**kw)  # type: ignore[arg-type]


def test_run_config_hash_changes_with_risk_buckets_leverage_and_costs() -> None:
    """Owner: sizing uses live equity, so equity is NOT in the hash."""
    base = _rch()
    assert _rch() == base
    assert _rch(risk_fraction=Decimal("0.01")) != base
    assert not any("equity" in n for n in inspect.signature(run_config_hash).parameters)
    assert _rch(risk=risk(("QQQ", "SPY"))) != base
    assert _rch(max_gross_leverage=Decimal(2)) != base
    assert _rch(cost_hash="d" * 64) != base
    with pytest.raises(ValueError, match="cost_hash"):
        _rch(cost_hash="")


def _queue(clock: FakeClock) -> ApprovalQueue:
    reg, _ = registry()
    return ApprovalQueue(Registry.from_mapping(registry_config()), reg.audit_log, clock,
                         approvers=["owner", "reviewer"])  # fmt: skip


def _approve(q: ApprovalQueue, run: str = RUN) -> str:
    r = q.submit(requested_by="research-lead", action=promotion.PAPER_AUTO_ENABLE,
                 payload={"strategy_id": "s1", "spec_hash": SPEC, "run_config_hash": run},
                 reason="fixture")  # fmt: skip
    q.decide(r.id, approver=OWNER, approve=True)
    return r.id


def _enable(q: ApprovalQueue, aid: str, run: str = RUN) -> None:
    promotion.enable_paper_auto(actor="research-lead", approvals=q, approval_id=aid,
                                strategy_id="s1", spec_hash=SPEC,
                                run_config_hash=run)  # fmt: skip


def test_paper_auto_refuses_another_run_config() -> None:
    store = _governance_gate_store()
    store.append(actor="gov", kind="evaluation", body=_ev("s1"))
    q = _queue(FakeClock(T0))
    other = "8" * 64
    aid = _approve(q, run=other)
    with pytest.raises(GateRefusedError, match="run config"):
        _enable(q, aid, run=other)
    st = store.status("s1")
    assert st is not None
    assert not st.paper_auto_enabled


def test_paper_auto_for_an_old_run_config_does_not_count() -> None:
    """A ledger entry naming another run-config hash (e.g. written before the run
    config changed) does not enable PAPER_AUTO."""
    store = _governance_gate_store()
    ev = store.append(actor="gov", kind="evaluation", body=_ev("s1"))
    store.append(actor="gov", kind="paper_auto_enabled", body=PaperAutoBody(
        strategy_id="s1", spec_hash=SPEC, run_config_hash="8" * 64,
        evaluation_seq=ev.seq, evaluation_hash=ev.hash, approval_id="x",
        approved_by="owner"))  # fmt: skip
    st = store.status("s1")
    assert st is not None
    assert st.harness_passed
    assert not st.paper_auto_enabled


# ---- 30-day expiry ---------------------------------------------------------


def test_an_unused_approval_expires_after_thirty_days(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _governance_gate_store()
    store.append(actor="gov", kind="evaluation", body=_ev("s1"))
    clock = FakeClock(T0)
    q = _queue(clock)
    aid = _approve(q)
    monkeypatch.setattr(promotion, "CLOCK", FakeClock(T0 + timedelta(days=30, seconds=1)))
    with pytest.raises(GateRefusedError, match="expired"):
        _enable(q, aid)
    st = store.status("s1")
    assert st is not None
    assert not st.paper_auto_enabled


def test_an_approval_used_within_thirty_days_works(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _governance_gate_store()
    store.append(actor="gov", kind="evaluation", body=_ev("s1"))
    q = _queue(FakeClock(T0))
    aid = _approve(q)
    monkeypatch.setattr(promotion, "CLOCK", FakeClock(T0 + timedelta(days=29)))
    _enable(q, aid)
    st = store.status("s1")
    assert st is not None
    assert st.paper_auto_enabled
    assert st.run_config_hash == RUN


def test_owner_config_sets_thirty_day_expiry() -> None:
    assert _cfg().paper_auto_approval_max_days == 30


# ---- Reviewer findings on e953adf --------------------------------------------


def test_a_perturbation_variant_cannot_be_the_candidate() -> None:
    """Promoting the best of a sweep would hide the selection inside the parent's
    DSR cluster; the variant must be proposed as a new spec (its own trial)."""
    reg, _ = registry()
    register(reg, "fam")
    w = _world()
    parent, v = _variant()
    w.trial(parent)
    out = w.trial(v, perturbation_of=parent.spec_hash())
    with pytest.raises(GateRefusedError, match="perturbation variant"):
        promotion.evaluate_candidate(actor="research-lead", trial_seq=out.entry.seq,
                                     trial_hash=out.entry.hash)  # fmt: skip
    store = _governance_gate_store()
    assert store.entries() == []
    refused = [e for e in store.audit_log.entries() if e.outcome.startswith("refused")]
    assert len(refused) == 1


def test_no_perturbation_chains() -> None:
    """A spec once recorded as a variant cannot later act as a parent, even after
    it is re-proposed (hill-climbing would otherwise get each hop's sweep free)."""
    reg, _ = registry()
    register(reg, "fam")
    w = _world()
    parent, v = _variant()
    w.trial(parent)
    w.trial(v, perturbation_of=parent.spec_hash())
    w.trial(v, stress=2)  # re-proposed on its own
    grandchild = next(p.spec for p in perturbations(v) if p.spec is not None)
    with pytest.raises(RegistryRefusedError, match="itself recorded as a perturbation"):
        w.trial(grandchild, perturbation_of=v.spec_hash())


def _forged_perturbation(reg: object, body: object, fragile: bool) -> None:
    from kestrel_validation.trials import RobustnessBody, TrialBody  # noqa: PLC0415

    assert isinstance(body, TrialBody)
    reg.record_robustness(actor="research-lead", body=RobustnessBody.model_validate({  # type: ignore[attr-defined]
        "family_id": body.family_id, "strategy_id": body.strategy_id,
        "spec_hash": body.spec_hash, "data_hash": body.data_hash,
        "cost_hash": body.cost_hash, "run_hash": body.key[3], "test": "perturbation",
        "params": {"cliff_threshold": 0.5}, "status": "ok",
        "summary": {"fragile": fragile}, "result_sha256": "e" * 64,
    }))  # fmt: skip


def test_a_forged_perturbation_summary_is_not_a_pass() -> None:
    """Reviewer (4D): the perturbation gate recomputes the verdict from the variant
    trials in the ledger; a summary with no (or disagreeing) trials never passes."""
    from kestrel_validation.trials import TrialBody  # noqa: PLC0415

    reg, _ = registry()
    register(reg, "fam")
    parent, _ = _variant()
    out = _world().trial(parent)
    body = TrialBody.model_validate(out.entry.body)
    _forged_perturbation(reg, body, fragile=False)
    g = promotion._perturbation_gate(reg, parent, body, _cfg())
    assert g.status is Status.CANNOT_EVALUATE
    assert "disagrees" in (g.detail or "")


def test_honest_sweep_agrees_with_the_ledger() -> None:
    from kestrel_validation.trials import TrialBody  # noqa: PLC0415

    reg, _ = registry()
    register(reg, "fam")
    w = _world()
    parent, _ = _variant()
    body = TrialBody.model_validate(w.trial(parent).entry.body)
    for p in perturbations(parent):
        if p.spec is not None:
            w.trial(p.spec, perturbation_of=parent.spec_hash())
    rob_fragile = promotion._ledger_fragile(reg, parent, body, 0.5)
    assert rob_fragile is not None
    _forged_perturbation(reg, body, fragile=rob_fragile)
    g = promotion._perturbation_gate(reg, parent, body, _cfg())
    assert g.status is (Status.FAIL if rob_fragile else Status.PASS)


def test_flat_replays_do_not_count_toward_the_pbo_floor() -> None:
    rets = tuple(0.001 * ((i % 7) - 3) for i in range(40))
    real = {f"{i:064x}": tuple(r + 0.0001 * i for r in rets) for i in range(6)}
    flat = {f"{100 + i:064x}": (0.0,) * 40 for i in range(4)}
    g = gc.gate_pbo({**real, **flat}, _cfg(), candidate=f"{0:064x}")
    assert g.status is Status.CANNOT_EVALUATE
    assert g.inputs["n_flat_excluded"] == 4


def test_a_variant_whose_universe_is_not_in_the_lake_blocks_pbo() -> None:
    reg, _ = registry()
    register(reg, "fam")
    w = _world()
    parent, _ = _variant()
    from kestrel_validation.trials import TrialBody  # noqa: PLC0415

    body = TrialBody.model_validate(w.trial(parent).entry.body)
    w.trial(window_spec(1, 9, family_id="fam", strategy_id="other"))

    class _NoLake:
        def bars_for(self, symbols: object) -> dict[str, list[object]]:
            return {s: [] for s in symbols}  # type: ignore[attr-defined]

    with pytest.raises(ValueError, match="not in the lake"):
        promotion._variants(reg=reg, body=body, inp=_NoLake(), sessions=(),  # type: ignore[arg-type]
                            candidate_returns=())  # fmt: skip


# ---- Owner: >= 4 independently proposed specs in the PBO set ------------------


def test_pbo_needs_four_independently_proposed_specs() -> None:
    rets = tuple(0.001 * ((i % 7) - 3) for i in range(40))
    variants = {f"{i:064x}": tuple(r + 0.0001 * i * (i % 3 + 1) for r in rets) for i in range(10)}
    cand = f"{0:064x}"
    three = frozenset(f"{i:064x}" for i in range(3))
    g = gc.gate_pbo(variants, _cfg(), candidate=cand, proposed=three)
    assert g.status is Status.CANNOT_EVALUATE
    assert g.inputs["n_proposed"] == 3
    four = frozenset(f"{i:064x}" for i in range(4))
    g = gc.gate_pbo(variants, _cfg(), candidate=cand, proposed=four)
    assert g.status is not Status.CANNOT_EVALUATE
    assert g.inputs["n_proposed"] == 4
    # a proposed spec that replays flat does not count
    flat = {**variants, f"{99:064x}": (0.0,) * 40}
    g = gc.gate_pbo(flat, _cfg(), candidate=cand, proposed=three | {f"{99:064x}"})
    assert g.status is Status.CANNOT_EVALUATE


def test_owner_config_sets_four_proposed_specs() -> None:
    assert _cfg().pbo_min_proposed == 4
    with pytest.raises(ValueError, match="cannot exceed"):
        _cfg(pbo_min_proposed=9)


def test_proposed_excludes_every_spec_ever_recorded_as_a_variant() -> None:
    reg, _ = registry()
    register(reg, "fam")
    w = _world()
    parent, v = _variant()
    w.trial(parent)
    w.trial(v, perturbation_of=parent.spec_hash())
    w.trial(v, stress=2)  # re-proposed: still a variant for this count
    other = window_spec(1, 9, family_id="fam", strategy_id="other")
    w.trial(other)
    got = promotion._proposed(reg, "fam")
    assert got == {parent.spec_hash(), other.spec_hash()}
