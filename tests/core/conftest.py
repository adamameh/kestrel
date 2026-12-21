"""Shared fixtures for kestrel_core tests. No network, no cloud."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from kestrel_core.audit import InMemoryAuditLog
from kestrel_core.clock import FakeClock
from kestrel_core.registry import Registry

T0 = datetime(2026, 12, 21, 15, 0, tzinfo=UTC)


def registry_config() -> dict[str, Any]:
    return {
        "teams": [
            {"id": "research", "lead": "research-lead"},
            {"id": "trading", "lead": "risk-monitor"},
        ],
        "agents": [
            {
                "id": "research-lead",
                "team": "research",
                "role": "lead researcher",
                "service_account": "sa-research",
                "tools": ["web.fetch", "harness.submit"],
                "budget": {"llm_usd": "5.00", "tool_calls": 10, "actions": 3},
                "gated_actions": ["publish_report"],
            },
            {
                "id": "research-sub",
                "team": "research",
                "role": "sub researcher",
                "service_account": "sa-research",
                "tools": ["web.fetch"],
                "budget": {"llm_usd": "1.00", "tool_calls": 5, "actions": 1},
            },
            {
                "id": "risk-monitor",
                "team": "trading",
                "role": "risk monitor",
                "service_account": "sa-trading",
                "tools": ["broker.read_positions"],
                "budget": {"llm_usd": "2.00", "tool_calls": 100, "actions": 0},
            },
        ],
    }


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(T0)


@pytest.fixture
def audit(clock: FakeClock) -> InMemoryAuditLog:
    return InMemoryAuditLog(clock)


@pytest.fixture
def registry_cfg() -> dict[str, Any]:
    """A fresh, mutable copy of the sample registry config."""
    return registry_config()


@pytest.fixture
def registry() -> Registry:
    return Registry.from_mapping(registry_config())
