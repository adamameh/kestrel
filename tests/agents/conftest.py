"""Harness for runtime tests: in-memory everything, fake LLM, dummy tools."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from kestrel_agents.dummy import (
    INJECTION_PAGE,
    DummyWorld,
    build_dummy_tools,
    dummy_registry_config,
)
from kestrel_agents.llm import FakeLLMClient
from kestrel_agents.orchestrator import Orchestrator
from kestrel_agents.runtime import AgentRuntime, RuntimeLimits
from kestrel_agents.tools import ToolRegistry
from kestrel_core.approvals import ApprovalQueue, ApprovalStore, Principal, PrincipalKind
from kestrel_core.audit import AuditEntry, InMemoryAuditLog
from kestrel_core.budgets import BudgetLedger, InMemoryBudgetStore
from kestrel_core.clock import FakeClock
from kestrel_core.kill_switch import InMemoryKillSwitchStore, KillSwitches
from kestrel_core.permissions import PermissionChecker
from kestrel_core.registry import Registry

T0 = datetime(2026, 12, 21, 15, 0, tzinfo=UTC)
APPROVER = "adam-human"


class FlakyAuditLog(InMemoryAuditLog):
    """In-memory audit log that can be told to fail every append (sink outage)."""

    fail = False

    def append(self, **kwargs: Any) -> AuditEntry:
        if self.fail:
            raise ConnectionError("audit sink down (simulated)")
        return super().append(**kwargs)


@dataclass
class Harness:
    clock: FakeClock
    audit: FlakyAuditLog
    registry: Registry
    world: DummyWorld
    tools: ToolRegistry
    switches: InMemoryKillSwitchStore
    kill: KillSwitches
    budgets: BudgetLedger
    approvals: ApprovalQueue
    llm: FakeLLMClient
    runtime: AgentRuntime
    orch: Orchestrator


@pytest.fixture
def make() -> Callable[..., Harness]:
    def _make(  # noqa: PLR0913 - test harness knobs
        script: Iterable[Mapping[str, Any]] = (),
        *,
        cfg: dict[str, Any] | None = None,
        cost: Decimal = Decimal("0.01"),
        on_call: Callable[[int], None] | None = None,
        limits: RuntimeLimits | None = None,
        approval_store: ApprovalStore | None = None,
    ) -> Harness:
        clock = FakeClock(T0)
        audit = FlakyAuditLog(clock)
        registry = Registry.from_mapping(cfg or dummy_registry_config())
        world = DummyWorld(pages={"article": INJECTION_PAGE, "plain": "hello"})
        tools = build_dummy_tools(world)
        switches = InMemoryKillSwitchStore({"global": False, "research": False, "opps": False})
        kill = KillSwitches(switches, audit)
        budgets = BudgetLedger(registry, InMemoryBudgetStore(), clock, audit)
        approvals = ApprovalQueue(
            registry, audit, clock, approvers=[APPROVER], store=approval_store
        )
        llm = FakeLLMClient(script, cost_usd=cost, on_call=on_call)
        runtime = AgentRuntime(
            registry=registry,
            tools=tools,
            llm=llm,
            kill_switches=kill,
            permissions=PermissionChecker(registry, audit),
            budgets=budgets,
            approvals=approvals,
            audit=audit,
            limits=limits,
        )
        orch = Orchestrator(registry=registry, runtime=runtime, kill_switches=kill, audit=audit)
        return Harness(
            clock, audit, registry, world, tools, switches, kill, budgets, approvals, llm,
            runtime, orch,
        )  # fmt: skip

    return _make


@pytest.fixture
def human() -> Principal:
    return Principal(id=APPROVER, kind=PrincipalKind.HUMAN)
