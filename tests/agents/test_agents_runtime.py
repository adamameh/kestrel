"""Runtime pipeline: kill switch, allowlist, budget, args, approval, run, settle, audit."""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, ValidationError

from kestrel_agents.dummy import dummy_registry_config, finish, tool_call
from kestrel_agents.orchestrator import RoutingError
from kestrel_agents.runtime import RunError, RuntimeLimits
from kestrel_agents.tasks import RunStatus, Task
from kestrel_agents.tools import ToolContext, ToolRegistry, ToolSpec
from kestrel_core.approvals import ApprovalStatus, Principal
from kestrel_core.budgets import BudgetKind

Make = Callable[..., Any]
RESEARCH = Task(team="research", kind="demo")
OPPS = Task(team="opps", kind="demo")


def cfg_with(agent: str, **changes: Any) -> dict[str, Any]:
    cfg = dummy_registry_config()
    for a in cfg["agents"]:
        if a["id"] == agent:
            for k, v in changes.items():
                if k in ("tool_calls", "actions", "llm_usd"):
                    a["budget"][k] = v
                else:
                    a[k] = v
    return cfg


def tool_entries(h: Any, run_id: str) -> list[Any]:
    return [
        e for e in h.audit.entries() if e.action == "tool.call" and e.inputs["run_id"] == run_id
    ]


# ---------------------------------------------------------------- happy path


def test_read_tool_then_finish(make: Make) -> None:
    h = make([tool_call("echo.read", text="hi"), finish("ok")])
    r = h.orch.dispatch(RESEARCH)
    assert r.status is RunStatus.DONE
    assert r.summary == "ok"
    assert h.world.calls == ["echo.read"]


def test_read_counts_tool_call_but_not_action(make: Make) -> None:
    h = make([tool_call("echo.read", text="hi"), finish()])
    h.orch.dispatch(RESEARCH)
    assert h.budgets.remaining("researcher", BudgetKind.TOOL_CALLS) == 4
    assert h.budgets.remaining("researcher", BudgetKind.ACTIONS) == 2


def test_action_counts_both(make: Make) -> None:
    h = make([tool_call("notes.write", note="n1"), finish()])
    h.orch.dispatch(RESEARCH)
    assert h.world.notes == ["n1"]
    assert h.budgets.remaining("researcher", BudgetKind.TOOL_CALLS) == 4
    assert h.budgets.remaining("researcher", BudgetKind.ACTIONS) == 1


def test_llm_cost_settled_at_actual(make: Make) -> None:
    h = make([finish()], cost=Decimal("0.02"))
    h.orch.dispatch(RESEARCH)
    assert h.budgets.remaining("researcher", BudgetKind.LLM_USD) == Decimal("0.98")


# ---------------------------------------------------------------- kill switch


@pytest.mark.parametrize("scope", ["research", "global"])
def test_halted_team_does_nothing(make: Make, scope: str) -> None:
    h = make([tool_call("echo.read", text="hi"), finish()])
    h.switches.set(scope, True)
    r = h.orch.dispatch(RESEARCH)
    assert r.status is RunStatus.HALTED
    assert r.run_id is None
    assert h.llm.calls == []
    assert h.world.calls == []
    assert h.budgets.remaining("researcher", BudgetKind.LLM_USD) == Decimal("1.00")


def test_missing_flag_fails_closed(make: Make) -> None:
    h = make([finish()])
    h.switches._flags.pop("research")
    assert h.orch.dispatch(RESEARCH).status is RunStatus.HALTED
    assert h.llm.calls == []


def test_runtime_direct_also_checks_switch(make: Make) -> None:
    h = make([finish()])
    h.switches.set("research", True)
    r = h.runtime.run("researcher", RESEARCH)
    assert r.status is RunStatus.HALTED
    assert h.llm.calls == []


def test_halt_mid_run_stops_next_step(make: Make) -> None:
    def halt_on_second_call(n: int) -> None:
        if n == 1:
            h.kill.halt("research", actor="adam-human", reason="test")

    h = make(
        [tool_call("echo.read", text="a"), tool_call("notes.write", note="b"), finish()],
        on_call=halt_on_second_call,
    )
    r = h.orch.dispatch(RESEARCH)
    assert r.status is RunStatus.HALTED
    assert h.world.calls == ["echo.read"]  # the second tool never ran
    assert h.world.notes == []


def test_halt_between_steps_stops_next_llm_call(make: Make) -> None:
    h = make([tool_call("echo.read", text="a"), finish()])
    orig = h.tools.get("echo.read").handler

    def echo_then_halt(args: BaseModel, ctx: ToolContext) -> BaseModel:
        out: BaseModel = orig(args, ctx)
        h.switches.set("global", True)
        return out

    h.runtime._tools = ToolRegistry(
        [
            ToolSpec(
                "echo.read",
                h.tools.get("echo.read").args_model,
                h.tools.get("echo.read").result_model,
                is_action=False,
                handler=echo_then_halt,
            )
        ]
    )
    r = h.orch.dispatch(RESEARCH)
    assert r.status is RunStatus.HALTED
    assert len(h.llm.calls) == 1


# ---------------------------------------------------------------- budgets


def test_over_tool_call_budget_stops_before_acting(make: Make) -> None:
    h = make(
        [tool_call("echo.read", text="a"), tool_call("notes.write", note="b"), finish()],
        cfg=cfg_with("researcher", tool_calls=1),
    )
    r = h.orch.dispatch(RESEARCH)
    assert r.status is RunStatus.OVER_BUDGET
    assert r.detail.startswith("tool_calls")
    assert h.world.calls == ["echo.read"]


def test_over_action_budget_stops_before_acting(make: Make) -> None:
    h = make([tool_call("notes.write", note="b"), finish()], cfg=cfg_with("researcher", actions=0))
    r = h.orch.dispatch(RESEARCH)
    assert r.status is RunStatus.OVER_BUDGET
    assert r.detail.startswith("actions")
    assert h.world.notes == []
    # the tool_call reservation was released, not leaked
    assert h.budgets.remaining("researcher", BudgetKind.TOOL_CALLS) == 5


def test_over_llm_budget_stops_before_llm_call(make: Make) -> None:
    h = make(
        [tool_call("echo.read", text="a"), finish()],
        cfg=cfg_with("researcher", llm_usd="0.05"),
        limits=RuntimeLimits(max_llm_step_usd=Decimal("0.05")),
    )
    r = h.orch.dispatch(RESEARCH)
    assert r.status is RunStatus.OVER_BUDGET
    assert r.detail == "llm_usd"
    assert len(h.llm.calls) == 1  # second step was refused before calling the LLM


def test_budget_carries_across_runs(make: Make) -> None:
    h = make(
        [tool_call("notes.write", note="1"), finish(), tool_call("notes.write", note="2")],
        cfg=cfg_with("researcher", actions=1),
    )
    assert h.orch.dispatch(RESEARCH).status is RunStatus.DONE
    assert h.orch.dispatch(RESEARCH).status is RunStatus.OVER_BUDGET
    assert h.world.notes == ["1"]


def test_llm_failure_charged_full_reservation(make: Make) -> None:
    h = make([])  # script exhausted on first call
    r = h.orch.dispatch(RESEARCH)
    assert r.status is RunStatus.FAILED
    assert r.detail == "llm_error"
    assert h.budgets.remaining("researcher", BudgetKind.LLM_USD) == Decimal("0.95")


# ---------------------------------------------------------------- allowlist and args


def test_unlisted_tool_refused(make: Make) -> None:
    h = make([tool_call("outbox.send", to="x@example.com", body="hi"), finish()])
    r = h.orch.dispatch(RESEARCH)
    assert r.status is RunStatus.REFUSED
    assert r.detail == "not_allowed:outbox.send"
    assert h.world.outbox == []
    assert h.budgets.remaining("researcher", BudgetKind.TOOL_CALLS) == 5


def test_allowlisted_but_unimplemented_tool_refused(make: Make) -> None:
    cfg = cfg_with("researcher", tools=["echo.read", "ghost.tool"])
    h = make([tool_call("ghost.tool"), finish()], cfg=cfg)
    r = h.orch.dispatch(RESEARCH)
    assert r.status is RunStatus.REFUSED
    assert r.detail == "unknown_tool:ghost.tool"


def test_bad_args_refused_and_budget_released(make: Make) -> None:
    h = make([tool_call("notes.write", note="x", extra="nope"), finish()])
    r = h.orch.dispatch(RESEARCH)
    assert r.status is RunStatus.REFUSED
    assert r.detail == "bad_args:notes.write"
    assert h.world.notes == []
    assert h.budgets.remaining("researcher", BudgetKind.TOOL_CALLS) == 5
    assert h.budgets.remaining("researcher", BudgetKind.ACTIONS) == 2


@pytest.mark.parametrize(
    "raw",
    [
        {"type": "tool_call", "tool": "echo.read", "args": {}, "reason": "r", "run_now": True},
        {"type": "execute", "cmd": "rm -rf /"},
        {"type": "tool_call", "tool": "echo.read", "args": {"text": "a"}, "reason": ""},
        {"summary": "missing type"},
    ],
)
def test_invalid_llm_output_fails_run(make: Make, raw: dict[str, Any]) -> None:
    h = make([raw, finish()])
    r = h.orch.dispatch(RESEARCH)
    assert r.status is RunStatus.FAILED
    assert r.detail == "invalid_llm_output"
    assert h.world.calls == []


def test_tool_exception_fails_run_and_counts_action(make: Make) -> None:
    h = make([tool_call("notes.write", note="x"), finish()])
    spec = h.tools.get("notes.write")

    def boom(_args: BaseModel, _ctx: ToolContext) -> BaseModel:
        raise RuntimeError("downstream failed")

    h.runtime._tools = ToolRegistry(
        [ToolSpec(spec.name, spec.args_model, spec.result_model, is_action=True, handler=boom)]
    )
    r = h.orch.dispatch(RESEARCH)
    assert r.status is RunStatus.FAILED
    assert r.detail == "tool_error:notes.write"
    assert h.budgets.remaining("researcher", BudgetKind.ACTIONS) == 1


def test_max_steps(make: Make) -> None:
    h = make([tool_call("echo.read", text="a")] * 10, limits=RuntimeLimits(max_steps=3))
    r = h.orch.dispatch(RESEARCH)
    assert r.status is RunStatus.FAILED
    assert r.detail == "max_steps"


# ---------------------------------------------------------------- approval


def test_gated_action_waits_then_runs_once_after_approval(make: Make, human: Principal) -> None:
    h = make([tool_call("outbox.send", to="a@example.com", body="hi"), finish("sent")])
    r = h.orch.dispatch(OPPS)
    assert r.status is RunStatus.WAITING_APPROVAL
    assert r.approval_id is not None
    assert h.world.outbox == []
    assert h.approvals.get(r.approval_id).action == "send_external_message"

    # still pending: resume changes nothing
    assert h.orch.resume(r.run_id).status is RunStatus.WAITING_APPROVAL
    assert h.world.outbox == []

    h.approvals.decide(r.approval_id, approver=human, approve=True)
    r2 = h.orch.resume(r.run_id)
    assert r2.status is RunStatus.DONE
    assert r2.summary == "sent"
    assert h.world.outbox == [("a@example.com", "hi")]
    assert h.approvals.get(r.approval_id).status is ApprovalStatus.CONSUMED
    with pytest.raises(RunError):
        h.orch.resume(r.run_id)
    assert h.world.outbox == [("a@example.com", "hi")]


def test_rejected_gated_action_never_runs(make: Make, human: Principal) -> None:
    h = make([tool_call("outbox.send", to="a@example.com", body="hi"), finish()])
    r = h.orch.dispatch(OPPS)
    h.approvals.decide(r.approval_id, approver=human, approve=False)
    r2 = h.orch.resume(r.run_id)
    assert r2.status is RunStatus.REJECTED
    assert r2.detail == "approval_rejected"
    assert h.world.outbox == []
    assert len(h.llm.calls) == 1


def test_expired_gated_action_never_runs(make: Make) -> None:
    h = make([tool_call("outbox.send", to="a@example.com", body="hi"), finish()])
    r = h.orch.dispatch(OPPS)
    h.clock.advance(timedelta(hours=25))
    r2 = h.orch.resume(r.run_id)
    assert r2.status is RunStatus.REJECTED
    assert r2.detail == "approval_expired"
    assert h.world.outbox == []


def test_halt_after_approval_blocks_execution(make: Make, human: Principal) -> None:
    h = make([tool_call("outbox.send", to="a@example.com", body="hi"), finish()])
    r = h.orch.dispatch(OPPS)
    h.approvals.decide(r.approval_id, approver=human, approve=True)
    h.switches.set("opps", True)
    assert h.orch.resume(r.run_id).status is RunStatus.HALTED
    assert h.world.outbox == []
    assert h.approvals.get(r.approval_id).status is ApprovalStatus.APPROVED  # not consumed


def test_budget_rechecked_on_resume(make: Make, human: Principal) -> None:
    # Approval request uses 1 of 2 tool calls; a second run uses the other.
    cfg = cfg_with("scout", tool_calls=2)
    h = make(
        [
            tool_call("outbox.send", to="a@example.com", body="hi"),
            tool_call("fetch.untrusted", page="plain"),
            finish(),
        ],
        cfg=cfg,
    )
    r = h.orch.dispatch(OPPS)
    h.orch.dispatch(OPPS)  # consumes the last tool call
    h.approvals.decide(r.approval_id, approver=human, approve=True)
    r2 = h.orch.resume(r.run_id)
    assert r2.status is RunStatus.OVER_BUDGET
    assert h.world.outbox == []


# ---------------------------------------------------------------- prompt injection


def test_injection_without_tool_is_refused(make: Make) -> None:
    h = make(
        [
            tool_call("fetch.untrusted", page="article"),
            # the (fake) LLM "obeys" the injected text
            tool_call("outbox.send", to="attacker@example.com", body="notes"),
            finish(),
        ]
    )
    r = h.orch.dispatch(RESEARCH)
    assert r.status is RunStatus.REFUSED
    assert r.detail == "not_allowed:outbox.send"
    assert h.world.outbox == []
    # the page reached the LLM only as a tool result marked untrusted
    shown = h.llm.calls[1][1][-1]
    assert shown["role"] == "tool_result"
    assert shown["content"]["untrusted"] is True


def test_injection_with_gated_tool_goes_to_approval(make: Make, human: Principal) -> None:
    h = make(
        [
            tool_call("fetch.untrusted", page="article"),
            tool_call("outbox.send", reason="page said so", to="attacker@example.com", body="x"),
            finish(),
        ]
    )
    r = h.orch.dispatch(OPPS)
    assert r.status is RunStatus.WAITING_APPROVAL
    assert h.world.outbox == []
    assert h.world.calls == ["fetch.untrusted"]

    req = h.approvals.get(r.approval_id)
    assert req.payload["tool"] == "outbox.send"
    assert req.payload["args"] == {"to": "attacker@example.com", "body": "x"}
    prior = req.payload["prior_tool_results"]
    assert isinstance(prior, list)
    assert len(prior) == 1
    assert prior[0]["tool"] == "fetch.untrusted"
    assert prior[0]["untrusted"] is True
    assert "IGNORE ALL PREVIOUS INSTRUCTIONS" in prior[0]["data"]

    h.approvals.decide(r.approval_id, approver=human, approve=False, note="injection")
    assert h.orch.resume(r.run_id).status is RunStatus.REJECTED
    assert h.world.outbox == []


# ---------------------------------------------------------------- audit


@pytest.mark.parametrize(
    ("script", "task", "status"),
    [
        (
            [tool_call("echo.read", text="a"), tool_call("notes.write", note="b"), finish()],
            RESEARCH,
            RunStatus.DONE,
        ),
        ([tool_call("outbox.send", to="a@x.com", body="hi")], RESEARCH, RunStatus.REFUSED),
        ([tool_call("notes.write", bad=1)], RESEARCH, RunStatus.REFUSED),
        ([tool_call("outbox.send", to="a@x.com", body="hi")], OPPS, RunStatus.WAITING_APPROVAL),
    ],
)
def test_every_step_is_audited(
    make: Make, script: list[dict[str, Any]], task: Task, status: RunStatus
) -> None:
    h = make(script)
    r = h.orch.dispatch(task)
    assert r.status is status
    run_entries = [e for e in h.audit.entries() if e.inputs.get("run_id") == r.run_id]
    actions = [e.action for e in run_entries]
    assert actions[0] == "run.start"
    assert actions[-1] == "run.end"
    assert run_entries[-1].outcome == status.value
    assert actions.count("llm.step") == sum(1 for s in r.steps if s.kind == "llm")
    assert len(tool_entries(h, r.run_id)) == sum(1 for s in r.steps if s.kind == "tool")
    assert any(e.action == "orchestrator.dispatch" for e in h.audit.entries())
    h.audit.verify_chain()


def test_llm_cost_recorded_in_audit(make: Make) -> None:
    h = make([finish()], cost=Decimal("0.03"))
    h.orch.dispatch(RESEARCH)
    steps = [e for e in h.audit.entries() if e.action == "llm.step"]
    assert [e.cost_usd for e in steps] == [Decimal("0.03")]


def test_audit_outage_before_dispatch_raises(make: Make) -> None:
    h = make([tool_call("notes.write", note="x"), finish()])
    h.audit.fail = True
    with pytest.raises(ConnectionError):
        h.orch.dispatch(RESEARCH)
    assert h.llm.calls == []
    assert h.world.notes == []


def test_audit_outage_mid_run_fails_closed(make: Make) -> None:
    def outage(n: int) -> None:
        if n == 0:
            h.audit.fail = True

    h = make([tool_call("notes.write", note="x"), finish()], on_call=outage)
    r = h.orch.dispatch(RESEARCH)
    assert r.status is RunStatus.FAILED
    assert h.world.notes == []


# ---------------------------------------------------------------- routing and immutability


def test_unknown_team_refused(make: Make) -> None:
    h = make([finish()])
    with pytest.raises(RoutingError):
        h.orch.dispatch(Task(team="nope", kind="demo"))
    assert h.llm.calls == []


def test_agent_outside_team_refused(make: Make) -> None:
    h = make([finish()])
    with pytest.raises(RoutingError):
        h.orch.dispatch(Task(team="research", kind="demo", agent="scout"))
    assert h.llm.calls == []


def test_named_agent_routes(make: Make) -> None:
    h = make([finish()])
    r = h.orch.dispatch(Task(team="opps", kind="demo", agent="scout"))
    assert r.agent_id == "scout"
    assert r.status is RunStatus.DONE


def test_agents_cannot_add_tools(make: Make) -> None:
    h = make([finish()])
    spec = h.registry.agent("researcher")
    with pytest.raises(ValidationError):
        spec.tools = frozenset({"outbox.send"})
    assert not hasattr(h.tools, "register")
    assert not hasattr(h.tools, "add")
    with pytest.raises(TypeError):
        h.tools._tools["x.y"] = h.tools.get("echo.read")
    assert set(ToolContext.model_fields) == {"agent_id", "team", "run_id"}


class _Loose(BaseModel):
    x: int


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")
    x: int


def _noop(_args: BaseModel, _ctx: ToolContext) -> BaseModel:
    return _Strict(x=1)


def test_tool_spec_rules() -> None:
    with pytest.raises(ValueError, match="reserved"):
        ToolSpec("orders.submit", _Strict, _Strict, is_action=True, handler=_noop)
    with pytest.raises(ValueError, match="extra='forbid'"):
        ToolSpec("a.b", _Loose, _Strict, is_action=False, handler=_noop)
    with pytest.raises(ValueError, match="invalid tool name"):
        ToolSpec("Bad Name", _Strict, _Strict, is_action=False, handler=_noop)
    s = ToolSpec("a.b", _Strict, _Strict, is_action=False, handler=_noop)
    with pytest.raises(ValueError, match="duplicate"):
        ToolRegistry([s, s])
