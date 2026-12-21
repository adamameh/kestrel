"""Human approval queue: only humans decide, decisions final, expiry, single use."""

from __future__ import annotations

from datetime import timedelta

import pytest
from tests.gcp.fakes import FakeDocStore

from kestrel_core.approvals import (
    ApprovalQueue,
    ApprovalStatus,
    ApprovalStore,
    InMemoryApprovalStore,
    Principal,
    PrincipalKind,
)
from kestrel_core.audit import InMemoryAuditLog
from kestrel_core.clock import FakeClock
from kestrel_core.errors import ApprovalError, RegistryError
from kestrel_core.registry import Registry
from kestrel_gcp.stores import FirestoreApprovalStore

OWNER = Principal(id="owner", kind=PrincipalKind.HUMAN)


@pytest.fixture(params=["memory", "firestore"])
def q(
    registry: Registry, audit: InMemoryAuditLog, clock: FakeClock, request: pytest.FixtureRequest
) -> ApprovalQueue:
    """Every guarantee test runs against the in-memory and the Firestore store."""
    store: ApprovalStore = (
        FirestoreApprovalStore(FakeDocStore(), FakeDocStore())
        if request.param == "firestore"
        else InMemoryApprovalStore()
    )
    return ApprovalQueue(registry, audit, clock, approvers=["owner"], store=store)


def submit(q: ApprovalQueue) -> str:
    return q.submit(
        requested_by="research-lead", action="publish_report", payload={"id": 7}, reason="weekly"
    ).id


def test_submit_is_pending_with_24h_expiry(q: ApprovalQueue) -> None:
    r = q.get(submit(q))
    assert r.status is ApprovalStatus.PENDING
    assert r.expires_at - r.created_at == timedelta(hours=24)
    assert [p.id for p in q.pending()] == [r.id]


def test_human_approves(q: ApprovalQueue) -> None:
    rid = submit(q)
    r = q.decide(rid, approver=OWNER, approve=True, note="ok")
    assert (r.status, r.decided_by) == (ApprovalStatus.APPROVED, "owner")
    assert q.pending() == ()


def test_agent_cannot_approve(q: ApprovalQueue, audit: InMemoryAuditLog) -> None:
    rid = submit(q)
    agent = Principal(id="research-lead", kind=PrincipalKind.AGENT)
    with pytest.raises(ApprovalError, match="not_human"):
        q.decide(rid, approver=agent, approve=True)
    assert q.get(rid).status is ApprovalStatus.PENDING
    assert audit.entries()[-1].outcome == "refused:not_human"


def test_agent_claiming_human_but_not_on_list_refused(q: ApprovalQueue) -> None:
    rid = submit(q)
    with pytest.raises(ApprovalError, match="not_an_approver"):
        q.decide(
            rid, approver=Principal(id="research-lead", kind=PrincipalKind.HUMAN), approve=True
        )


def test_approver_ids_cannot_collide_with_agents(
    registry: Registry, audit: InMemoryAuditLog, clock: FakeClock
) -> None:
    with pytest.raises(ValueError, match="collide"):
        ApprovalQueue(registry, audit, clock, approvers=["owner", "research-lead"])
    with pytest.raises(ValueError, match="at least one"):
        ApprovalQueue(registry, audit, clock, approvers=[])


def test_decisions_are_final(q: ApprovalQueue) -> None:
    rid = submit(q)
    q.decide(rid, approver=OWNER, approve=False)
    with pytest.raises(ApprovalError, match="not_pending:rejected"):
        q.decide(rid, approver=OWNER, approve=True)


def test_expired_request_cannot_be_approved(q: ApprovalQueue, clock: FakeClock) -> None:
    rid = submit(q)
    clock.advance(timedelta(hours=24))
    with pytest.raises(ApprovalError, match="not_pending:expired"):
        q.decide(rid, approver=OWNER, approve=True)
    assert q.get(rid).status is ApprovalStatus.EXPIRED
    assert q.pending() == ()


def test_unknown_requester_rejected(q: ApprovalQueue) -> None:
    with pytest.raises(RegistryError):
        q.submit(requested_by="ghost", action="x", payload={}, reason="r")


def test_unknown_request_id(q: ApprovalQueue) -> None:
    with pytest.raises(ApprovalError):
        q.get("nope")
    with pytest.raises(ApprovalError, match="unknown_request"):
        q.decide("nope", approver=OWNER, approve=True)


def test_consume_is_single_use_and_requester_only(q: ApprovalQueue) -> None:
    rid = submit(q)
    with pytest.raises(ApprovalError):
        q.consume(rid, agent_id="research-lead")  # not yet approved
    q.decide(rid, approver=OWNER, approve=True)
    with pytest.raises(ApprovalError):
        q.consume(rid, agent_id="research-sub")  # not the requester
    assert q.consume(rid, agent_id="research-lead").status is ApprovalStatus.CONSUMED
    with pytest.raises(ApprovalError):
        q.consume(rid, agent_id="research-lead")  # replay


def test_returned_requests_are_copies(q: ApprovalQueue) -> None:
    rid = submit(q)
    r = q.get(rid)
    r.payload["id"] = 999
    assert q.get(rid).payload["id"] == 7


def test_full_lifecycle_audited(q: ApprovalQueue, audit: InMemoryAuditLog) -> None:
    rid = submit(q)
    q.decide(rid, approver=OWNER, approve=True)
    q.consume(rid, agent_id="research-lead")
    assert [(e.action, e.outcome) for e in audit.entries()] == [
        ("approval.submit", "pending"),
        ("approval.decide", "approved"),
        ("approval.consume", "consumed"),
    ]
    audit.verify_chain()
