"""Phase 4D owner decisions (second round): DSR clusters, PBO over every family
spec with an 8-variant floor, run-config binding and the 30-day approval expiry.

Synthetic data only; the planted-edge-at-~90-sessions check is in
test_gates_known_answers.py.
"""

from __future__ import annotations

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
        "starting_equity": Decimal(100000),
        "risk": risk(("QQQ",)),
        "max_gross_leverage": Decimal(1),
        "cost_hash": "c" * 64,
    }
    kw.update(over)
    return run_config_hash(**kw)  # type: ignore[arg-type]


def test_run_config_hash_changes_with_equity_buckets_leverage_and_costs() -> None:
    base = _rch()
    assert _rch() == base
    assert _rch(starting_equity=Decimal(200000)) != base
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
