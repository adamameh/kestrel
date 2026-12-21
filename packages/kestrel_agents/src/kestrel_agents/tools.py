"""Tool definitions and the frozen tool registry.

A tool has typed args and result models, says whether it is an *action* (changes
something outside the agent), and may name an approval gate (``gate_as``). The
handler is called only by ``AgentRuntime``'s pipeline; nothing else may call it
(enforced by tests/agents/test_agents_isolation.py).

Handlers receive validated args and a ``ToolContext`` that carries ids only: no
handle to the registry, runtime, budgets or approvals, so a tool cannot widen an
agent's permissions.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from pydantic import BaseModel, ConfigDict

from kestrel_core.registry import RESERVED_TOOL_PREFIXES, TOOL_PATTERN

__all__ = ["Handler", "ToolContext", "ToolRegistry", "ToolSpec"]


class ToolContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    agent_id: str
    team: str
    run_id: str


Handler = Callable[[BaseModel, ToolContext], BaseModel]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    args_model: type[BaseModel]
    result_model: type[BaseModel]
    is_action: bool
    handler: Handler = field(repr=False)
    gate_as: str | None = None
    description: str = ""

    def __post_init__(self) -> None:
        if not re.fullmatch(TOOL_PATTERN, self.name) or len(self.name) > 128:
            raise ValueError(f"invalid tool name {self.name!r}")
        if self.name.startswith(RESERVED_TOOL_PREFIXES):
            raise ValueError(f"tool {self.name!r} is reserved for the deterministic executor")
        for m in (self.args_model, self.result_model):
            if m.model_config.get("extra") != "forbid":
                raise ValueError(f"{self.name}: {m.__name__} must set extra='forbid'")


class ToolRegistry:
    """Immutable once built: there is no register/add method."""

    __slots__ = ("_tools",)

    def __init__(self, specs: Iterable[ToolSpec]) -> None:
        tools: dict[str, ToolSpec] = {}
        for s in specs:
            if s.name in tools:
                raise ValueError(f"duplicate tool {s.name!r}")
            tools[s.name] = s
        self._tools: Mapping[str, ToolSpec] = MappingProxyType(tools)

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def names(self) -> frozenset[str]:
        return frozenset(self._tools)
