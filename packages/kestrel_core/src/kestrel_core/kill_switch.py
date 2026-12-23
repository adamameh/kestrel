"""Kill switches: one global, one per team (hard rule 8).

State lives behind ``KillSwitchStore`` (Firestore later, in-memory now) so it can be
set without a deploy. Fail closed: a store error or a missing flag counts as HALTED.

Halting blocks anything that adds risk or acts: entries, risk increases, agent
actions. It NEVER blocks a flatten or a risk-reducing order, so a halt can always
be followed by getting flat. Order-path callers must classify with
``classify_order`` (derived from position and order), never by self-declaration.
"""

from __future__ import annotations

import contextlib
import threading
from enum import StrEnum
from typing import Final, Protocol

from kestrel_core.audit import AuditLog
from kestrel_core.errors import Halted

__all__ = [
    "FORECASTING_SCOPE",
    "GLOBAL_SCOPE",
    "RISK_REDUCING",
    "ActionKind",
    "InMemoryKillSwitchStore",
    "KillSwitchStore",
    "KillSwitches",
    "classify_order",
]

GLOBAL_SCOPE: Final = "global"
# The forecast jobs (Phase 5A.2b). Halted: nothing is issued or accepted; scoring goes on.
FORECASTING_SCOPE: Final = "forecasting"


class ActionKind(StrEnum):
    ENTRY = "entry"  # open, add to, or flip a position
    INCREASE_RISK = "increase_risk"  # e.g. widen a stop
    AGENT_ACTION = "agent_action"  # any non-order agent action
    FLATTEN = "flatten"  # close a position entirely
    REDUCE_RISK = "reduce_risk"  # partial close, tighten stop, cancel an entry order


RISK_REDUCING: Final = frozenset({ActionKind.FLATTEN, ActionKind.REDUCE_RISK})


def classify_order(position_qty: int, order_qty: int) -> ActionKind:
    """Classify a signed order (+buy/-sell) against a signed position.

    Only an order that moves the position toward zero without crossing it is
    risk-reducing; anything that opens, adds, or flips is an ENTRY.
    """
    if order_qty == 0:
        raise ValueError("order_qty must be non-zero")
    if position_qty == 0 or (position_qty > 0) == (order_qty > 0):
        return ActionKind.ENTRY
    if abs(order_qty) == abs(position_qty):
        return ActionKind.FLATTEN
    if abs(order_qty) < abs(position_qty):
        return ActionKind.REDUCE_RISK
    return ActionKind.ENTRY  # crosses zero: opens new risk on the other side


class KillSwitchStore(Protocol):
    def get(self, scope: str) -> bool | None:
        """True = halted, False = running, None = no flag recorded."""
        ...

    def set(self, scope: str, halted: bool) -> None: ...


class InMemoryKillSwitchStore:
    def __init__(self, initial: dict[str, bool] | None = None) -> None:
        self._flags = dict(initial or {})
        self._lock = threading.Lock()
        self.fail_reads = False  # simulate an unreachable store

    def get(self, scope: str) -> bool | None:
        if self.fail_reads:
            raise ConnectionError("kill switch store unavailable (simulated)")
        with self._lock:
            return self._flags.get(scope)

    def set(self, scope: str, halted: bool) -> None:
        with self._lock:
            self._flags[scope] = halted


class KillSwitches:
    def __init__(self, store: KillSwitchStore, audit: AuditLog) -> None:
        self._store = store
        self._audit = audit

    def _read(self, scope: str) -> bool:
        try:
            v = self._store.get(scope)
        except Exception:  # noqa: BLE001 - any store failure must fail closed
            return True
        return v is not False  # None (unknown) or True -> halted

    def is_halted(self, team: str | None = None) -> bool:
        if self._read(GLOBAL_SCOPE):
            return True
        return team is not None and self._read(team)

    def guard(self, action: ActionKind, *, team: str | None, actor: str) -> None:
        """Raise ``Halted`` if ``action`` adds risk while halted. Always audited."""
        if action in RISK_REDUCING:
            # An audit outage must never block a flatten.
            with contextlib.suppress(Exception):
                self._audit.append(
                    actor=actor,
                    action="kill_switch.guard",
                    inputs={"kind": action.value, "team": team},
                    outcome="allowed:risk_reducing",
                )
            return
        halted = self.is_halted(team)
        self._audit.append(
            actor=actor,
            action="kill_switch.guard",
            inputs={"kind": action.value, "team": team},
            outcome="blocked:halted" if halted else "allowed",
        )
        if halted:
            raise Halted(f"{action.value} blocked: kill switch set or unknown (team={team})")

    def halt(self, scope: str, *, actor: str, reason: str) -> None:
        self._store.set(scope, True)
        self._audit.append(
            actor=actor,
            action="kill_switch.halt",
            inputs={"scope": scope, "reason": reason},
            outcome="set",
        )

    def resume(self, scope: str, *, actor: str, reason: str) -> None:
        self._store.set(scope, False)
        self._audit.append(
            actor=actor,
            action="kill_switch.resume",
            inputs={"scope": scope, "reason": reason},
            outcome="cleared",
        )
