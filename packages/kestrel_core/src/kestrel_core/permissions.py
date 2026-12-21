"""Permission model: deny-by-default tool allowlists and approval gating.

Every authorization decision is written to the audit log, allowed or denied.
Actions in ``ALWAYS_GATED`` need human approval regardless of agent config
(hard rule 11).
"""

from __future__ import annotations

from typing import Final

from kestrel_core.audit import AuditLog
from kestrel_core.errors import PermissionDenied
from kestrel_core.registry import Registry

__all__ = ["ALWAYS_GATED", "PermissionChecker"]

ALWAYS_GATED: Final = frozenset(
    {
        "spend_money",
        "move_money",
        "sign_up",
        "send_external_message",
        "post_publicly",
        "deploy",
    }
)


class PermissionChecker:
    def __init__(self, registry: Registry, audit: AuditLog) -> None:
        self._registry = registry
        self._audit = audit

    def is_allowed(self, agent_id: str, tool: str) -> bool:
        if not self._registry.has_agent(agent_id):
            allowed, why = False, "denied:unknown_agent"
        elif tool in self._registry.agent(agent_id).tools:
            allowed, why = True, "allowed"
        else:
            allowed, why = False, "denied:not_in_allowlist"
        self._audit.append(
            actor=agent_id, action="permission.check", inputs={"tool": tool}, outcome=why
        )
        return allowed

    def authorize(self, agent_id: str, tool: str) -> None:
        if not self.is_allowed(agent_id, tool):
            raise PermissionDenied(f"agent {agent_id!r} may not use tool {tool!r}")

    def requires_approval(self, agent_id: str, action: str) -> bool:
        """True if ``action`` must go through the human approval queue. Unknown agent: True."""
        if action in ALWAYS_GATED or not self._registry.has_agent(agent_id):
            return True
        return action in self._registry.agent(agent_id).gated_actions
