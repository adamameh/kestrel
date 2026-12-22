"""Phase 4D: the governance gate ledger, the owner's config and PAPER_AUTO enablement
(no engine). Crafted evaluation records stand in for real ones."""

from __future__ import annotations

import json
import math
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from tests.core.conftest import registry_config
from tests.validation.helpers import registry

from kestrel_alerts.builder import GateRecord, resolve_exec_mode
from kestrel_alerts.schema import ExecMode
from kestrel_core.approvals import ApprovalQueue, Principal, PrincipalKind
from kestrel_core.clock import FakeClock
from kestrel_core.registry import Registry
from kestrel_validation import gates, promotion
from kestrel_validation.gates import (
    HOLDOUT_GATES,
    IN_SAMPLE_GATES,
    EvaluationBody,
    GateConfig,
    GateIntegrityError,
    GateRefusedError,
    GateResult,
    HoldoutResult,
    Status,
    _governance_gate_store,
    combine,
    gate_status,
    load_gate_config,
)

REAL_CONFIG = Path(__file__).resolve().parents[2] / "config" / "governance" / "gates.json"
OWNER = Principal(id="owner", kind=PrincipalKind.HUMAN)
OTHER_HUMAN = Principal(id="reviewer", kind=PrincipalKind.HUMAN)
SPEC = "b" * 64
RUN = "9" * 64  # run-config hash (fixture)
P, F, CE = Status.PASS, Status.FAIL, Status.CANNOT_EVALUATE


def test_owner_config_is_pinned() -> None:
    """Owner-approved values (2026-12-21). Changing them needs the owner and this test."""
    cfg = GateConfig.model_validate_json(REAL_CONFIG.read_text())
    assert cfg.model_dump(mode="json", exclude={"note"}) == {
        "dsr_min": 0.95, "pbo_max": 0.20, "pbo_blocks": 10, "pbo_min_variants": 8,
        "pbo_min_proposed": 4,
        "cost_stress": 2,
        "min_independent_trades": 200, "min_corr_sessions": 60, "mc_max_drawdown": 0.15,
        "mc_block_sizes": [5, 10, 20], "mc_min_paths": 2000, "min_full_years": 5,
        "min_positive_year_share": 0.70, "max_best_year_share": 0.40, "null_p_max": 0.05,
        "null_min_n": 200, "null_drop_rate_max": 0.05, "perturbation_cliff_max": 0.50,
        "corr_max_abs": 0.50, "corr_min_overlap": 120, "holdout_min_trades": 30,
        "holdout_sharpe_ratio_min": 0.25, "paper_auto_approval_max_days": 30,
        "approved_by": "adam", "approved_on": "2026-12-21",
    }  # fmt: skip


def test_config_has_no_defaults(tmp_path: Path) -> None:
    data = json.loads(REAL_CONFIG.read_text())
    for key in data:
        if key == "note":
            continue
        broken = {k: v for k, v in data.items() if k != key}
        p = tmp_path / f"{key}.json"
        p.write_text(json.dumps(broken))
        cfg, why = load_gate_config(p)
        assert cfg is None, key
        assert "invalid" in why
    assert load_gate_config(tmp_path / "missing.json")[0] is None


def test_combine() -> None:
    assert combine([P, P]) is P
    assert combine([P, CE]) is CE
    assert combine([CE, F, P]) is F
    assert combine([]) is CE


def _ev(sid: str = "s1", *, status: Status = P, spec: str = SPEC,
        returns: tuple[float, ...] = ()) -> EvaluationBody:  # fmt: skip
    ins = tuple(GateResult(name=n, status=F if (status is F and n == "dsr") else P)
                for n in sorted(IN_SAMPLE_GATES))  # fmt: skip
    in_status = combine([g.status for g in ins])
    holdout = None
    if in_status is P:
        hs = P if status is P else CE
        holdout = HoldoutResult(status=hs, gates=tuple(
            GateResult(name=n, status=hs if n == "holdout_trades" else P)
            for n in sorted(HOLDOUT_GATES)))  # fmt: skip
    return EvaluationBody(
        strategy_id=sid, family_id="fam", spec_hash=spec, candidate_hash="c" * 64,
        trial_seq=1, trial_hash="d" * 64, data_hash="d", cost_hash="c", run_hash="e" * 64,
        run_config_hash=RUN,
        trial_git_sha="t", evaluator_git_sha="t", registry_head="0" * 64,
        in_sample=ins, in_sample_status=in_status, holdout=holdout, status=status,
        sessions=tuple(date(2024, 1, i + 1) for i in range(len(returns))), returns=returns,
    )  # fmt: skip


def test_record_status_must_follow_from_the_gates() -> None:
    ok = _ev()
    data = ok.model_dump(mode="json")
    with pytest.raises(ValueError, match="overall status"):
        EvaluationBody.model_validate({**data, "status": "FAIL"})
    with pytest.raises(ValueError, match="in_sample_status"):
        EvaluationBody.model_validate({**data, "in_sample_status": "FAIL"})
    failed = _ev(status=F).model_dump(mode="json")
    with pytest.raises(ValueError, match="only after every in-sample gate"):
        EvaluationBody.model_validate({**failed, "holdout": data["holdout"]})
    with pytest.raises(ValueError, match="overall status"):  # PASS but holdout never read
        EvaluationBody.model_validate({**data, "holdout": None})
    with pytest.raises(ValueError, match="inf or NaN"):
        _ev(returns=(math.nan,))


def test_chain_verifies_and_tampering_fails_closed() -> None:
    store = _governance_gate_store()
    store.append(actor="gov", kind="evaluation", body=_ev("s1"))
    store.append(actor="gov", kind="evaluation", body=_ev("s2", status=F))
    st = gate_status("s1")
    assert st is not None
    assert st.harness_passed
    path = gates.GATES_DIR / "gates.jsonl"
    lines = path.read_text().splitlines()
    rec = json.loads(lines[1])
    rec["body"]["status"] = "PASS"  # someone edits a FAIL into a PASS
    path.write_text("\n".join([lines[0], json.dumps(rec)]) + "\n")
    with pytest.raises(GateIntegrityError):
        gate_status("s2")
    path.write_text(lines[0] + "\n")  # tail truncation: caught by the audit anchor
    with pytest.raises(GateIntegrityError, match="anchor"):
        gate_status("s1")


def test_alerts_fail_closed_on_a_broken_gate_ledger() -> None:
    store = _governance_gate_store()
    store.append(actor="gov", kind="evaluation", body=_ev("s1"))
    (gates.GATES_DIR / "gates.jsonl").write_text("not json\n")
    with pytest.raises(GateIntegrityError, match="unreadable"):
        gate_status("s1")

    class Reader:
        def get(self, strategy_id: str) -> GateRecord | None:
            st = gate_status(strategy_id)
            return (
                None
                if st is None
                else GateRecord.model_validate(
                    st.model_dump(
                        include={"strategy_id", "spec_hash", "harness_passed", "paper_auto_enabled"}
                    )
                )
            )

    mode, why = resolve_exec_mode("s1", ExecMode.PAPER_AUTO, Reader(), SPEC)
    assert mode is ExecMode.ALERT_ONLY
    assert why is not None
    assert "unreadable" in why


def _queue() -> ApprovalQueue:
    reg, _ = registry()
    return ApprovalQueue(Registry.from_mapping(registry_config()), reg.audit_log,
                         FakeClock(datetime(2026, 12, 21, tzinfo=UTC)),
                         approvers=["owner", "reviewer"])  # fmt: skip


def _approval(q: ApprovalQueue, *, by: Principal = OWNER, action: str = promotion.PAPER_AUTO_ENABLE,
              sid: str = "s1", spec: str = SPEC) -> str:  # fmt: skip
    r = q.submit(requested_by="research-lead", action=action,
                 payload={"strategy_id": sid, "spec_hash": spec, "run_config_hash": RUN},
                 reason="fixture")  # fmt: skip
    q.decide(r.id, approver=by, approve=True)
    return r.id


def _enable(q: ApprovalQueue, aid: str, sid: str = "s1", spec: str = SPEC) -> None:
    promotion.enable_paper_auto(actor="research-lead", approvals=q, approval_id=aid,
                                strategy_id=sid, spec_hash=spec, run_config_hash=RUN)  # fmt: skip


def test_paper_auto_needs_an_owner_approval_for_the_passed_spec() -> None:
    store = _governance_gate_store()
    store.append(actor="gov", kind="evaluation", body=_ev("s1"))
    q = _queue()
    refusals = [
        _approval(q, by=OTHER_HUMAN),  # an approver, but not the owner
        _approval(q, action="holdout_extra_read"),
        _approval(q, spec="f" * 64),  # not the passed spec
    ]
    for aid in refusals:
        with pytest.raises(GateRefusedError):
            _enable(q, aid, spec=q.get(aid).payload["spec_hash"])  # type: ignore[arg-type]
    pending = q.submit(requested_by="research-lead", action=promotion.PAPER_AUTO_ENABLE,
                       payload={"strategy_id": "s1", "spec_hash": SPEC},
                       reason="fixture")  # fmt: skip
    with pytest.raises(GateRefusedError):
        _enable(q, pending.id)
    st = gate_status("s1")
    assert st is not None
    assert not st.paper_auto_enabled
    aid = _approval(q)
    _enable(q, aid)
    st = gate_status("s1")
    assert st is not None
    assert st.paper_auto_enabled
    with pytest.raises(GateRefusedError):  # single use (consumed)
        _enable(q, aid)


def test_paper_auto_refused_without_a_pass_and_void_after_a_new_evaluation() -> None:
    store = _governance_gate_store()
    store.append(actor="gov", kind="evaluation", body=_ev("s1", status=F))
    q = _queue()
    with pytest.raises(GateRefusedError, match="no active gate pass"):
        _enable(q, _approval(q))
    store.append(actor="gov", kind="evaluation", body=_ev("s1"))
    _enable(q, _approval(q))
    st = gate_status("s1")
    assert st is not None
    assert st.paper_auto_enabled
    # A new evaluation (a changed spec) voids the enablement even when it passes.
    store.append(actor="gov", kind="evaluation", body=_ev("s1", spec="9" * 64))
    st = gate_status("s1")
    assert st is not None
    assert st.harness_passed
    assert not st.paper_auto_enabled
    assert st.spec_hash == "9" * 64


def test_revocation_clears_pass_and_enablement_and_needs_a_record() -> None:
    store = _governance_gate_store()
    with pytest.raises(GateRefusedError, match="no gate record"):
        promotion.revoke_gate(actor="owner", strategy_id="s1", reason="fixture")
    store.append(actor="gov", kind="evaluation", body=_ev("s1"))
    q = _queue()
    _enable(q, _approval(q))
    promotion.revoke_gate(actor="ops", strategy_id="s1", reason="kill: fixture")
    st = gate_status("s1")
    assert st is not None
    assert st.revoked
    assert not st.harness_passed
    assert not st.paper_auto_enabled
    assert st.shadow_start is None
    assert store.promoted() == []
    audit = [e.action for e in store.audit_log.entries()]
    assert "gates.revocation" in audit


def test_promoted_lists_only_live_passes() -> None:
    store = _governance_gate_store()
    store.append(actor="gov", kind="evaluation", body=_ev("a"))
    store.append(actor="gov", kind="evaluation", body=_ev("b", status=CE))
    store.append(actor="gov", kind="evaluation", body=_ev("c"))
    promotion.revoke_gate(actor="ops", strategy_id="c", reason="fixture")
    assert [ev.strategy_id for _, ev in store.promoted()] == ["a"]


def test_pass_must_carry_every_gate_and_holdout_gates() -> None:
    data = _ev().model_dump(mode="json")
    short = [g for g in data["in_sample"] if g["name"] != "regimes"]
    with pytest.raises(ValueError, match="every in-sample and holdout gate"):
        EvaluationBody.model_validate({**data, "in_sample": short})
    with pytest.raises(ValueError, match="needs its gates"):
        EvaluationBody.model_validate({**data, "holdout": {"status": "PASS", "gates": []}})


def test_too_few_holdout_trades_is_cannot_evaluate_even_if_others_fail() -> None:
    from kestrel_validation.gates import holdout_status  # noqa: PLC0415

    gs = [GateResult(name="holdout_trades", status=CE),
          GateResult(name="holdout_sharpe", status=F)]  # fmt: skip
    assert holdout_status(gs) is CE
    assert holdout_status([GateResult(name="holdout_sharpe", status=F)]) is F


def test_an_emptied_audit_log_cannot_hide_a_truncated_revocation() -> None:
    """Review finding: deleting the anchor and cutting the last line (a revocation)
    must not bring a pass back."""
    store = _governance_gate_store()
    store.append(actor="gov", kind="evaluation", body=_ev("s1"))
    promotion.revoke_gate(actor="ops", strategy_id="s1", reason="fixture")
    path = gates.GATES_DIR / "gates.jsonl"
    path.write_text(path.read_text().splitlines()[0] + "\n")
    (gates.GATES_DIR / "audit.jsonl").write_text("")
    with pytest.raises(GateIntegrityError, match="no audit-log anchor"):
        gate_status("s1")
    with pytest.raises(GateIntegrityError, match="no audit-log anchor"):
        promotion.revoke_gate(actor="ops", strategy_id="s1", reason="again")
