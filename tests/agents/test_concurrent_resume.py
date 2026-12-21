"""Concurrent resume of one waiting run executes the approved tool at most once.

The interleaving is forced: the first resume is paused inside its kill-switch read
(after it has claimed the run) while the second resume runs to completion."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

import pytest
from tests.gcp.fakes import FakeDocStore

from kestrel_agents.dummy import finish, tool_call
from kestrel_agents.runtime import RunError
from kestrel_agents.tasks import RunResult, RunStatus, Task
from kestrel_core.approvals import (
    ApprovalStatus,
    ApprovalStore,
    InMemoryApprovalStore,
    Principal,
)
from kestrel_gcp.stores import FirestoreApprovalStore

OPPS = Task(team="opps", kind="demo")


def _store(kind: str) -> ApprovalStore:
    if kind == "firestore":
        return FirestoreApprovalStore(FakeDocStore(), FakeDocStore())
    return InMemoryApprovalStore()


@pytest.mark.parametrize("backend", ["memory", "firestore"])
def test_second_resume_is_refused_and_tool_runs_once(
    make: Callable[..., Any], human: Principal, backend: str
) -> None:
    h = make(
        [tool_call("outbox.send", to="a@example.com", body="hi"), finish("sent")],
        approval_store=_store(backend),
    )
    r = h.orch.dispatch(OPPS)
    h.approvals.decide(r.approval_id, approver=human, approve=True)

    entered, release = threading.Event(), threading.Event()
    real_get = h.switches.get
    paused = {"done": False}

    def slow_get(scope: str) -> bool | None:
        if threading.current_thread().name == "first" and not paused["done"]:
            paused["done"] = True
            entered.set()
            assert release.wait(5)
        value: bool | None = real_get(scope)
        return value

    h.switches.get = slow_get
    out: dict[str, RunResult | Exception] = {}

    def first() -> None:
        try:
            out["first"] = h.orch.resume(r.run_id)
        except Exception as exc:  # noqa: BLE001 - asserted below
            out["first"] = exc

    t = threading.Thread(target=first, name="first")
    t.start()
    assert entered.wait(5)  # first resume has claimed the run and is paused
    with pytest.raises(RunError):
        h.orch.resume(r.run_id)
    release.set()
    t.join(5)

    res = out["first"]
    assert isinstance(res, RunResult)
    assert res.status is RunStatus.DONE
    assert h.world.outbox == [("a@example.com", "hi")]
    assert h.approvals.get(r.approval_id).status is ApprovalStatus.CONSUMED


@pytest.mark.parametrize("backend", ["memory", "firestore"])
def test_consumed_approval_cannot_authorise_a_second_run_path(
    make: Callable[..., Any], human: Principal, backend: str
) -> None:
    """Even if a second caller reached consume (e.g. another process), it is refused."""
    h = make(
        [tool_call("outbox.send", to="a@example.com", body="hi"), finish("sent")],
        approval_store=_store(backend),
    )
    r = h.orch.dispatch(OPPS)
    h.approvals.decide(r.approval_id, approver=human, approve=True)
    assert h.orch.resume(r.run_id).status is RunStatus.DONE
    with pytest.raises(Exception, match="not consumable"):
        h.approvals.consume(r.approval_id, agent_id=h.runtime.get(r.run_id).agent_id)
    assert h.world.outbox == [("a@example.com", "hi")]
