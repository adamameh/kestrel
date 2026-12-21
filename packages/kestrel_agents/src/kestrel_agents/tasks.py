"""Task and run result models shared by the orchestrator and runtime."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from kestrel_core.domain_types import AgentId, TeamId

__all__ = ["RunResult", "RunStatus", "StepRecord", "Task"]


class Task(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    team: TeamId
    kind: str = Field(min_length=1, max_length=64)
    payload: dict[str, JsonValue] = Field(default_factory=dict)
    agent: AgentId | None = None  # default: the team lead


class RunStatus(StrEnum):
    RUNNING = "running"
    DONE = "done"
    WAITING_APPROVAL = "waiting_approval"
    HALTED = "halted"
    REFUSED = "refused"
    OVER_BUDGET = "over_budget"
    REJECTED = "rejected"  # a human rejected the gated call, or it expired
    FAILED = "failed"


class StepRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: str  # "llm" | "tool"
    tool: str | None = None
    outcome: str


class RunResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str | None  # None when the orchestrator refused before creating a run
    agent_id: str
    status: RunStatus
    detail: str = ""
    steps: tuple[StepRecord, ...] = ()
    summary: str | None = None
    approval_id: str | None = None
