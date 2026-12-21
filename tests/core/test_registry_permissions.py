"""Registry validation and deny-by-default tool permissions."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from kestrel_core.audit import InMemoryAuditLog
from kestrel_core.errors import PermissionDenied, RegistryError
from kestrel_core.permissions import ALWAYS_GATED, PermissionChecker
from kestrel_core.registry import Registry


def test_valid_config_loads(registry: Registry) -> None:
    assert registry.agent("research-lead").team == "research"
    assert {a.id for a in registry.agents_in("research")} == {"research-lead", "research-sub"}


@pytest.mark.parametrize(
    "mutate",
    [
        lambda c: c["agents"].append(copy.deepcopy(c["agents"][0])),  # duplicate agent
        lambda c: c["teams"].append({"id": "research", "lead": "research-lead"}),
        lambda c: c["agents"][0].update(team="nope"),  # unknown team
        lambda c: c["teams"][0].update(lead="risk-monitor"),  # lead from another team
        lambda c: c["agents"][2].update(service_account="sa-research"),  # SA across teams
        lambda c: c["agents"][0]["tools"].append("orders.submit"),  # reserved for executor
        lambda c: c["agents"][0]["tools"].append("Bad Tool"),
        lambda c: c["agents"][0].update(extra_field=1),
        lambda c: c["agents"][0]["budget"].update(llm_usd="-1"),
    ],
)
def test_invalid_configs_rejected(registry_cfg: dict[str, Any], mutate: Any) -> None:
    mutate(registry_cfg)
    with pytest.raises(RegistryError):
        Registry.from_mapping(registry_cfg)


def test_unknown_ids_raise(registry: Registry) -> None:
    with pytest.raises(RegistryError):
        registry.agent("ghost")
    with pytest.raises(RegistryError):
        registry.team("ghost")


def test_allowlisted_tool_allowed(registry: Registry, audit: InMemoryAuditLog) -> None:
    PermissionChecker(registry, audit).authorize("research-lead", "harness.submit")
    assert audit.entries()[-1].outcome == "allowed"


def test_unlisted_tool_denied_and_audited(registry: Registry, audit: InMemoryAuditLog) -> None:
    pc = PermissionChecker(registry, audit)
    with pytest.raises(PermissionDenied):
        pc.authorize("research-sub", "harness.submit")  # lead has it, sub does not
    e = audit.entries()[-1]
    assert (e.actor, e.action, e.outcome) == (
        "research-sub",
        "permission.check",
        "denied:not_in_allowlist",
    )


def test_unknown_agent_denied(registry: Registry, audit: InMemoryAuditLog) -> None:
    pc = PermissionChecker(registry, audit)
    assert not pc.is_allowed("ghost", "web.fetch")
    assert audit.entries()[-1].outcome == "denied:unknown_agent"


def test_prefix_does_not_grant(registry: Registry, audit: InMemoryAuditLog) -> None:
    pc = PermissionChecker(registry, audit)
    assert not pc.is_allowed("research-sub", "web.fetch_all")
    assert not pc.is_allowed("research-sub", "web")


def test_requires_approval(registry: Registry, audit: InMemoryAuditLog) -> None:
    pc = PermissionChecker(registry, audit)
    assert pc.requires_approval("research-lead", "publish_report")  # agent-configured
    assert not pc.requires_approval("research-sub", "publish_report")
    for action in ALWAYS_GATED:
        assert pc.requires_approval("research-sub", action)
    assert pc.requires_approval("ghost", "anything")
