"""Phase 4E: the research -> governance submission path (decisions only; the
Pub/Sub transport is tested in tests/gcp/test_submissions_pubsub.py)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from tests.backtester.helpers import HYP, risk
from tests.validation.gate_world import FIRST, HOLDOUT_START, LAST, prepare, write_lake
from tests.validation.helpers import register
from tests.validation.synth import window_spec

from kestrel_core.strategy_spec import StrategySpec
from kestrel_validation import promotion, trials
from kestrel_validation.chain_store import MemoryObjects
from kestrel_validation.submissions import MARKER_PREFIX, MAX_BYTES, NotYet, Outcome, drain_one
from kestrel_validation.trials import LedgerIntegrityError, TrialRegistry

NOW = datetime(2026, 12, 21, 12, tzinfo=UTC)


def _msg(kind: str, body: dict[str, Any], *, sid: str | None = None, **over: Any) -> bytes:
    m = {"submission_id": sid or uuid.uuid4().hex, "submitted_at": NOW.isoformat(),
         "actor": "research-lead", "kind": kind, "body": body, **over}  # fmt: skip
    return json.dumps(m).encode()


def _decide(raw: bytes, reg: TrialRegistry, markers: MemoryObjects) -> tuple[Outcome, str]:
    return drain_one(raw, registry=reg, markers=markers, now=NOW)


@pytest.fixture
def gov() -> TrialRegistry:
    """The governance registry the drain appends to (conftest temp dir)."""
    return trials.governance_registry()


def _request(spec: StrategySpec, *, last: date = LAST) -> dict[str, Any]:
    return {"spec": json.loads(spec.canonical_json()), "first_session": FIRST.isoformat(),
            "last_session": last.isoformat(), "starting_equity": "100000",
            "risk": risk(spec.universe).model_dump(mode="json")}  # fmt: skip


def test_family_is_recorded_once_with_the_claimed_actor(gov: TrialRegistry) -> None:
    m = MemoryObjects()
    raw = _msg("family", {"family_id": "fam-sub", "hypothesis": HYP})
    assert _decide(raw, gov, m)[0] is Outcome.RECORDED
    assert gov.family("fam-sub") is not None
    assert gov.entries()[-1].actor == "submitted:research-lead"
    # redelivery of the same message: duplicate, no second entry
    assert _decide(raw, gov, m)[0] is Outcome.DUPLICATE
    assert len(gov.entries()) == 1
    mark = json.loads(next(v for k, v in m.data.items() if k.startswith(MARKER_PREFIX)))
    assert mark["outcome"] == "recorded"
    # a new submission of the same family is refused by the registry, and final
    assert _decide(_msg("family", {"family_id": "fam-sub", "hypothesis": HYP}), gov, m)[0] \
        is Outcome.REFUSED  # fmt: skip


def test_governance_runs_the_requested_trial_and_retries_until_the_family_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = prepare(tmp_path, monkeypatch)
    write_lake(world.root, seed=5, drift=lambda _d: 0.0, holdout_drift=0.0)
    gov = trials.governance_registry()
    spec = window_spec(20, 30, family_id="fam-req", strategy_id="req")
    m = MemoryObjects()
    raw = _msg("trial_request", _request(spec))
    # Out of order (trial before its family): not a decision. Nothing written,
    # no marker, so Pub/Sub redelivers it.
    with pytest.raises(NotYet):
        _decide(raw, gov, m)
    assert m.data == {}
    assert gov.trial_count() == 0
    register(gov, "fam-req")
    assert _decide(raw, gov, m)[0] is Outcome.RECORDED
    (t,) = gov.trials()
    assert t.status == "ok"
    assert t.stress == 1
    assert t.git_sha != "test-sha"  # governance's evaluator, not the submitter's
    assert gov.entries()[-1].actor == "submitted:research-lead"
    assert _decide(raw, gov, m)[0] is Outcome.DUPLICATE
    # Each request is a counted trial: research has no unrecorded backtests.
    assert (
        _decide(
            _msg(
                "trial_request",
                _request(window_spec(20, 40, family_id="fam-req", strategy_id="req2")),
            ),
            gov,
            m,
        )[0]
        is Outcome.RECORDED
    )
    assert gov.trial_count() == 2
    # Windows reaching the sealed holdout and unknown symbols are refused.
    late = _msg("trial_request", _request(spec, last=HOLDOUT_START))
    assert _decide(late, gov, m)[0] is Outcome.REFUSED
    alien = spec.model_copy(update={"universe": ("ZZZZ",)})
    assert _decide(_msg("trial_request", _request(alien)), gov, m)[0] is Outcome.REFUSED
    assert gov.trial_count() == 2


@pytest.mark.slow
def test_robustness_request_runs_with_the_governance_seed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = prepare(tmp_path, monkeypatch)
    write_lake(world.root, seed=5, drift=lambda _d: 0.0, holdout_drift=0.0)
    gov = trials.governance_registry()
    register(gov, "fam-rob")
    spec = window_spec(20, 30, family_id="fam-rob", strategy_id="rob")
    m = MemoryObjects()
    tid = uuid.uuid4().hex
    rob = _msg("robustness_request", {"trial_submission_id": tid})
    with pytest.raises(NotYet):  # robustness before its trial: retried
        _decide(rob, gov, m)
    assert _decide(_msg("trial_request", _request(spec), sid=tid), gov, m)[0] is Outcome.RECORDED
    other = _msg("robustness_request", {"trial_submission_id": tid}, actor="someone-else")
    assert _decide(other, gov, m)[0] is Outcome.REFUSED
    assert _decide(rob, gov, m)[0] is Outcome.RECORDED
    cand = gov.trials()[0]  # the requested trial (the suite re-runs it at 1x)
    seed = promotion.governance_seed(cand.key)
    runs = {r.test: r for r in gov.robustness_runs()}
    assert runs["null"].params["seed"] == seed
    assert runs["bootstrap"].params["seed"] == seed
    assert {t.stress for t in gov.trials()} >= {1, 2, 3}  # governance ran the stress


@pytest.mark.parametrize("raw", [
    b"not json",
    _msg("holdout_read", {}),  # never accepted from research
    _msg("trial", {"spec": {}}),  # recorded results are never accepted (4E)
    _msg("robustness", {}),
    _msg("family", {"family_id": "f"}, extra=1),
    _msg("family", {"family_id": "f", "hypothesis": HYP}, sid="short"),
    _msg("family", {"family_id": "f", "hypothesis": HYP}, actor="Evil Actor!"),
    _msg("trial_request", {"spec": {}}),  # body fails the request schema
    _msg("robustness_request", {"trial_submission_id": "x"}),
])  # fmt: skip
def test_malformed_or_forbidden_submissions_are_refused_and_audited(
    gov: TrialRegistry, raw: bytes
) -> None:
    before = len(gov.audit_log.entries())
    assert _decide(raw, gov, MemoryObjects())[0] is Outcome.REFUSED
    assert len(gov.entries()) == 0
    assert len(gov.audit_log.entries()) == before + 1


def test_oversized_message_is_refused(gov: TrialRegistry) -> None:
    assert _decide(b"x" * (MAX_BYTES + 1), gov, MemoryObjects())[0] is Outcome.REFUSED


def test_broken_ledger_is_not_a_decision(gov: TrialRegistry) -> None:
    register(gov, "fam-a")
    gov = trials.governance_registry()
    (trials.GOVERNANCE_DIR / "ledger.jsonl").write_text("garbage\n")
    m = MemoryObjects()
    with pytest.raises((LedgerIntegrityError, ValueError)):
        _decide(_msg("family", {"family_id": "fam-b", "hypothesis": HYP}), gov, m)
    assert m.data == {}  # no marker: the message will be redelivered
