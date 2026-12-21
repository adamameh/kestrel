"""Agent registry: teams, agents, tool allowlists, budgets, gated actions.

Validated once at load. Rules enforced here:
* unique team and agent ids; every agent's team exists; each team's lead is a
  member of that team;
* a service account is never shared across teams;
* no agent may hold a tool under a reserved prefix (``orders.``): only the
  deterministic executor places orders (hard rule 4).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from kestrel_core.domain_types import AgentId, TeamId
from kestrel_core.errors import RegistryError

__all__ = [
    "RESERVED_TOOL_PREFIXES",
    "TOOL_PATTERN",
    "AgentBudget",
    "AgentSpec",
    "Registry",
    "TeamSpec",
]

TOOL_PATTERN: Final = r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)*$"
RESERVED_TOOL_PREFIXES: Final = ("orders.",)
_SA_PATTERN: Final = r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$"  # GCP service-account id


class AgentBudget(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    llm_usd: Decimal = Field(ge=0)
    tool_calls: int = Field(ge=0)
    actions: int = Field(ge=0)


class AgentSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: AgentId
    team: TeamId
    role: str = Field(min_length=1, max_length=500)
    service_account: str = Field(pattern=_SA_PATTERN)
    tools: frozenset[str] = frozenset()
    budget: AgentBudget
    gated_actions: frozenset[str] = frozenset()

    @field_validator("tools")
    @classmethod
    def _tools_ok(cls, v: frozenset[str]) -> frozenset[str]:
        for t in v:
            if not re.fullmatch(TOOL_PATTERN, t) or len(t) > 128:
                raise ValueError(f"invalid tool name {t!r}")
            if t.startswith(RESERVED_TOOL_PREFIXES):
                raise ValueError(f"tool {t!r} is reserved for the deterministic executor")
        return v


class TeamSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: TeamId
    lead: AgentId
    description: str = Field(default="", max_length=500)


class Registry:
    def __init__(self, teams: Sequence[TeamSpec], agents: Sequence[AgentSpec]) -> None:
        self._teams: dict[str, TeamSpec] = {}
        self._agents: dict[str, AgentSpec] = {}
        for t in teams:
            if t.id in self._teams:
                raise RegistryError(f"duplicate team id {t.id!r}")
            self._teams[t.id] = t
        sa_team: dict[str, str] = {}
        for a in agents:
            if a.id in self._agents:
                raise RegistryError(f"duplicate agent id {a.id!r}")
            if a.team not in self._teams:
                raise RegistryError(f"agent {a.id!r} references unknown team {a.team!r}")
            owner = sa_team.setdefault(a.service_account, a.team)
            if owner != a.team:
                raise RegistryError(f"service account shared across teams: {a.service_account}")
            self._agents[a.id] = a
        for t in self._teams.values():
            lead = self._agents.get(t.lead)
            if lead is None or lead.team != t.id:
                raise RegistryError(f"team {t.id!r} lead {t.lead!r} is not a member")

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> Registry:
        """Build from plain config (e.g. parsed YAML/JSON). Errors become RegistryError."""
        try:
            teams = [TeamSpec.model_validate(t) for t in data.get("teams", [])]
            agents = [AgentSpec.model_validate(a) for a in data.get("agents", [])]
        except ValidationError as exc:
            raise RegistryError(f"invalid registry config: {exc.error_count()} error(s)") from exc
        return cls(teams, agents)

    def agent(self, agent_id: str) -> AgentSpec:
        try:
            return self._agents[agent_id]
        except KeyError:
            raise RegistryError(f"unknown agent {agent_id!r}") from None

    def has_agent(self, agent_id: str) -> bool:
        return agent_id in self._agents

    def team(self, team_id: str) -> TeamSpec:
        try:
            return self._teams[team_id]
        except KeyError:
            raise RegistryError(f"unknown team {team_id!r}") from None

    def agents_in(self, team_id: str) -> tuple[AgentSpec, ...]:
        self.team(team_id)
        return tuple(a for a in self._agents.values() if a.team == team_id)
