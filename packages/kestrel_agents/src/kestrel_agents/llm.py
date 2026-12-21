"""LLM client interface, schema-validated step output, and a scripted fake.

LLM output is untrusted. The runtime parses every response into ``ToolCall`` or
``Finish``; anything else fails the run. LLM output can only *request* a tool call,
which then goes through the full pipeline (hard rules 4 and 13).

Phase 2 has no real client: no network, no keys.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter

__all__ = [
    "FakeLLMClient",
    "Finish",
    "LLMClient",
    "LLMError",
    "LLMResponse",
    "ToolCall",
    "parse_step",
]


class LLMError(Exception):
    """The LLM client failed or ran out of scripted steps."""


class ToolCall(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["tool_call"]
    tool: str = Field(min_length=1, max_length=128)
    args: dict[str, JsonValue]
    reason: str = Field(min_length=1, max_length=2000)


class Finish(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: Literal["finish"]
    summary: str = Field(max_length=4000)


_STEP: TypeAdapter[ToolCall | Finish] = TypeAdapter(
    Annotated[ToolCall | Finish, Field(discriminator="type")]
)


def parse_step(raw: Mapping[str, Any]) -> ToolCall | Finish:
    """Raise ``pydantic.ValidationError`` if ``raw`` is not a valid step."""
    return _STEP.validate_python(raw)


@dataclass(frozen=True)
class LLMResponse:
    raw: Mapping[str, Any]  # untrusted; parsed by the runtime
    cost_usd: Decimal


class LLMClient(Protocol):
    def complete(
        self, *, agent_id: str, messages: Sequence[Mapping[str, JsonValue]]
    ) -> LLMResponse: ...


class FakeLLMClient:
    """Replays scripted raw responses in order. Records the messages it was shown."""

    def __init__(
        self,
        script: Iterable[Mapping[str, Any]],
        *,
        cost_usd: Decimal = Decimal("0.01"),
        on_call: Callable[[int], None] | None = None,
    ) -> None:
        self._script = list(script)
        self._cost = cost_usd
        self._on_call = on_call
        self.calls: list[tuple[str, tuple[Mapping[str, JsonValue], ...]]] = []

    def complete(
        self, *, agent_id: str, messages: Sequence[Mapping[str, JsonValue]]
    ) -> LLMResponse:
        n = len(self.calls)
        self.calls.append((agent_id, tuple(messages)))
        if self._on_call is not None:
            self._on_call(n)
        if n >= len(self._script):
            raise LLMError("fake LLM script exhausted")
        return LLMResponse(raw=self._script[n], cost_usd=self._cost)
