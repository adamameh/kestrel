"""Orchestrator: routes a Task to a team's lead (or a named member) and runs it.

Checks the team kill switch before creating a run, so a halted team does nothing:
no run, no LLM call, no tool call. The runtime re-checks before every step.
"""

from __future__ import annotations

from kestrel_agents.runtime import AgentRuntime
from kestrel_agents.tasks import RunResult, RunStatus, Task
from kestrel_core.audit import AuditLog
from kestrel_core.errors import Halted, KestrelError
from kestrel_core.kill_switch import ActionKind, KillSwitches
from kestrel_core.registry import Registry

__all__ = ["Orchestrator", "RoutingError"]


class RoutingError(KestrelError):
    """The task names an unknown team, or an agent outside that team."""


class Orchestrator:
    def __init__(
        self,
        *,
        registry: Registry,
        runtime: AgentRuntime,
        kill_switches: KillSwitches,
        audit: AuditLog,
    ) -> None:
        self._registry = registry
        self._runtime = runtime
        self._kill = kill_switches
        self._audit = audit

    def _route(self, task: Task) -> str:
        try:
            team = self._registry.team(task.team)
        except KestrelError:
            raise RoutingError(f"unknown team {task.team!r}") from None
        agent_id = task.agent or team.lead
        if not self._registry.has_agent(agent_id) or self._registry.agent(agent_id).team != team.id:
            raise RoutingError(f"agent {agent_id!r} is not in team {team.id!r}")
        return agent_id

    def dispatch(self, task: Task) -> RunResult:
        try:
            agent_id = self._route(task)
        except RoutingError as exc:
            self._audit.append(
                actor="orchestrator",
                action="orchestrator.dispatch",
                inputs={"team": task.team, "agent": task.agent, "kind": task.kind},
                outcome="refused:routing",
            )
            raise exc from None
        try:
            self._kill.guard(ActionKind.AGENT_ACTION, team=task.team, actor="orchestrator")
        except Halted:
            self._audit.append(
                actor="orchestrator",
                action="orchestrator.dispatch",
                inputs={"team": task.team, "agent": agent_id, "kind": task.kind},
                outcome="blocked:halted",
            )
            return RunResult(
                run_id=None, agent_id=agent_id, status=RunStatus.HALTED, detail="kill_switch"
            )
        self._audit.append(
            actor="orchestrator",
            action="orchestrator.dispatch",
            inputs={"team": task.team, "agent": agent_id, "kind": task.kind},
            outcome="dispatched",
        )
        return self._runtime.run(agent_id, task)

    def resume(self, run_id: str) -> RunResult:
        return self._runtime.resume(run_id)
