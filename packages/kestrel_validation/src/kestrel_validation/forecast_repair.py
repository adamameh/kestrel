"""Owner-run repair of the forecast ledger after a crash (Phase 5A.2b, F47).

An append creates the entry first and its head checkpoint second. A crash in between
leaves the chain exactly one entry ahead of the checkpoint, and the ledger then
refuses everything (by design). ``repair`` writes that one missing checkpoint and
nothing else: it never creates, edits or deletes an entry. Every other disagreement
is not a crash of this kind and is refused, for the owner to investigate.

The owner names the entry (seq and hash, as printed by ``inspect_ledger``), so a
repair cannot silently accept something other than what was looked at. The audit entry
comes first: no audit, no repair.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final, Literal, Protocol

from pydantic import JsonValue, ValidationError

from kestrel_core.audit import AuditLog
from kestrel_core.clock import Clock
from kestrel_validation.chain_store import HeadAnchor, ObjectChainStore
from kestrel_validation.forecast_ledger import (
    ForecastEntry,
    ForecastIntegrityError,
    ForecastRefused,
)

__all__ = ["LedgerState", "PositionedAnchor", "inspect_ledger", "repair_checkpoint"]

ACTION: Final = "forecast_ledger.repair"
Status = Literal["ok", "checkpoint_missing", "broken"]


class PositionedAnchor(HeadAnchor, Protocol):
    def position(self) -> tuple[int, str] | None: ...


@dataclass(frozen=True)
class LedgerState:
    status: Status
    entries: int
    head: str | None  # hash of the last entry
    checkpoint: int  # seq of the last checkpoint, 0 if none
    detail: str


def _compare(cur: Sequence[ForecastEntry], seq: int, h: str | None) -> tuple[Status, str]:
    """A verified chain against its checkpoint (``seq`` 0 if there is none)."""
    n = len(cur)
    status: Status = "broken"
    if seq > n:
        detail = "entries before the checkpoint are missing"
    elif seq > 0 and cur[seq - 1].hash != h:
        detail = f"checkpoint {seq} disagrees with its entry"
    elif seq == n:
        status, detail = "ok", "chain and checkpoint agree"
    elif seq == n - 1:
        e = cur[-1]
        status = "checkpoint_missing"
        detail = f"entry {n} ({e.kind}, {e.timestamp.isoformat()}, {e.actor}) has no checkpoint"
    else:
        detail = f"{n - seq} entries have no checkpoint, not one"
    return status, detail


def inspect_ledger(store: ObjectChainStore[ForecastEntry], anchor: PositionedAnchor) -> LedgerState:
    """Read-only. ``checkpoint_missing`` is the only state ``repair_checkpoint`` accepts."""
    try:
        cur = store.entries()  # verifies the whole chain
        for e in cur:
            e.parsed()
    except (ForecastIntegrityError, ValidationError) as exc:
        return LedgerState("broken", 0, None, 0, f"{type(exc).__name__}: {exc}"[:300])
    n, head = len(cur), cur[-1].hash if cur else None
    try:
        at = anchor.position()
    except ValueError as exc:
        return LedgerState("broken", n, head, 0, f"checkpoint: {exc}"[:300])
    seq, h = at if at is not None else (0, None)
    status, detail = _compare(cur, seq, h)
    return LedgerState(status, n, head, seq, detail)


def repair_checkpoint(  # noqa: PLR0913 - keyword-only wiring
    store: ObjectChainStore[ForecastEntry],
    anchor: PositionedAnchor,
    *,
    seq: int,
    entry_hash: str,
    actor: str,
    audit: AuditLog,
    clock: Clock,
) -> LedgerState:
    """Write the one missing checkpoint for the named entry; return the new state."""

    named: dict[str, JsonValue] = {"seq": seq, "hash": entry_hash}

    def note(outcome: str) -> None:
        audit.append(actor=actor, action=ACTION, inputs=named, outcome=outcome[:256])

    state = inspect_ledger(store, anchor)
    why = None
    if state.status != "checkpoint_missing":
        why = f"nothing to repair: {state.status}, {state.detail}"
    elif (seq, entry_hash) != (state.entries, state.head):
        why = "the named entry is not the one without a checkpoint"
    if why is not None:
        note(f"refused: {why}")
        raise ForecastRefused(why)
    # The crash may have come before the entry's own audit record: say what it was.
    e = store.entries()[-1]
    if e.hash != entry_hash:
        raise ForecastIntegrityError("the ledger changed during the repair")
    named["kind"] = e.kind
    if e.kind == "void":
        named["session"] = e.body["session"]  # every void is listed by date (owner)
    note("repairing: checkpoint added for an interrupted append")
    anchor.write(seq, entry_hash, clock.now())
    return inspect_ledger(store, anchor)
