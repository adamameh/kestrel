"""One-time copy of the old head checkpoints to create-only objects (F03). Not an entry
point: ``scripts/governance_job.py copy-heads`` checks the identity, opens the stores and
hands them over.

Before F03 the trial and gate ledgers and the audit log each kept their head in ONE object
in the audit-head bucket, overwritten in place. Now every checkpoint is its own create-only
object in the governance-ledger bucket. This copies what the old objects prove:

* ledgers: the chain is verified and must end exactly at the old checkpoint; then one
  checkpoint per entry is created, because ``AppendOnlyAnchor`` allows no gap;
* audit log: the old ``head.json`` did not say which of the two audit chains it belonged
  to, so the chain holding that entry is looked up; it becomes that chain's checkpoint 1.

Nothing is written unless every part checks out, and nothing old is changed. Safe to run
again: what is already copied is checked and left alone.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from kestrel_core.audit import AuditLog, verify_entries
from kestrel_core.errors import AuditIntegrityError
from kestrel_gcp.audit_gcs import Checkpoint, HeadCheckpointStore
from kestrel_validation.chain_store import AppendOnlyAnchor, CheckpointAnchor, Objects

__all__ = ["OLD_AUDIT", "OLD_GATES", "OLD_TRIALS", "CopyRefused", "Ledger", "copy_heads"]

OLD_TRIALS: Final = "ledgers/trials-head.json"
OLD_GATES: Final = "ledgers/gates-head.json"
OLD_AUDIT: Final = "head.json"


class CopyRefused(RuntimeError):  # noqa: N818 - a refusal, not a crash
    """The old checkpoints and the chains disagree: stop and investigate."""


@dataclass(frozen=True)
class Ledger:
    hashes: Sequence[str]  # of every entry, in order, from the verified chain
    old_name: str
    heads: str  # prefix of the new checkpoints


def _missing(name: str, led: Ledger, old: Objects, new: Objects) -> range:
    """The checkpoints still to create; raises if anything disagrees."""
    n = len(led.hashes)
    at = AppendOnlyAnchor(new, led.heads).position()
    have = at[0] if at is not None else 0
    if have > n:
        raise CopyRefused(f"{name}: {have} checkpoints for {n} entries")
    for seq in range(1, have + 1):
        raw = new.read(f"{led.heads}{seq:012d}.json")
        if raw is None or json.loads(raw).get("hash") != led.hashes[seq - 1]:
            raise CopyRefused(f"{name}: checkpoint {seq} disagrees with its entry")
    prev = CheckpointAnchor(old, led.old_name).position()
    if prev is not None and (prev[0] > n or led.hashes[prev[0] - 1] != prev[1]):
        raise CopyRefused(f"{name}: the old checkpoint disagrees with the chain")
    if have < n and (prev is None or prev[0] != n):
        # New checkpoints vouch for the chain only as far as the old one does.
        raise CopyRefused(f"{name}: {n} entries, old checkpoint at {prev[0] if prev else 'none'}")
    return range(have + 1, n + 1)


def _old_audit(old: Objects) -> Checkpoint | None:
    raw = old.read(OLD_AUDIT)
    if raw is None:
        return None
    d = json.loads(raw)
    if int(d["seq"]) == 0:  # written while the log was empty: it proves nothing
        return None
    return Checkpoint(seq=int(d["seq"]), hash=str(d["hash"]), written_at=str(d["written_at"]))


def _audit_target(cp: Checkpoint, chains: Mapping[str, AuditLog]) -> str:
    """The audit chain that holds the checkpointed entry (every chain is verified)."""
    found = []
    for prefix, log in chains.items():
        entries = log.entries()
        verify_entries(entries)
        if 1 <= cp.seq <= len(entries) and entries[cp.seq - 1].hash == cp.hash:
            found.append(prefix)
    if len(found) != 1:
        raise CopyRefused(f"audit: the old checkpoint (entry {cp.seq}) is in no audit chain")
    return found[0]


def copy_heads(  # noqa: PLR0913 - keyword-only wiring
    *,
    ledgers: Mapping[str, Ledger],
    chains: Mapping[str, AuditLog],
    old: Objects,
    new: Objects,
    audit: AuditLog,
    now: Callable[[], datetime],
    apply: bool,
    out: Callable[[str], object],
) -> int:
    """0 = copied, or nothing left to copy; 1 = refused (nothing written)."""
    try:
        todo = {name: _missing(name, led, old, new) for name, led in ledgers.items()}
        cp = _old_audit(old)
        target = _audit_target(cp, chains) if cp is not None else None
        store = HeadCheckpointStore(new, target) if target is not None else None
        done = store is not None and store.first() is not None
        if store is not None and cp is not None and done:
            first = store.first()
            if first is None or (first.seq, first.hash) != (cp.seq, cp.hash):
                raise CopyRefused(f"audit: checkpoint 1 of {target} is not the old checkpoint")
    except (CopyRefused, AuditIntegrityError, ValueError, KeyError) as exc:
        out(f"REFUSED, nothing copied: {exc}")
        return 1
    for name, led in ledgers.items():
        out(f"{name}: {len(led.hashes)} entries, {len(todo[name])} checkpoints to copy")
    if cp is None:
        out("audit: no old checkpoint")
    else:
        out(f"audit: old checkpoint at entry {cp.seq} of {target}: "
            f"{'already copied' if done else 'to copy'}")  # fmt: skip
    if not any(todo.values()) and (cp is None or done):
        out("nothing left to copy")
        return 0
    if not apply:
        out("dry run: nothing written (add --apply)")
        return 0
    # The audit entry first: no audit, no copy.
    audit.append(actor="governance-job", action="heads.copy",
                 inputs={**{k: len(v) for k, v in todo.items()},
                         "audit": 0 if cp is None or done else 1},
                 outcome="copying old head checkpoints to create-only objects")  # fmt: skip
    for name, led in ledgers.items():
        anchor = AppendOnlyAnchor(new, led.heads)
        for seq in todo[name]:
            anchor.write(seq, led.hashes[seq - 1], now())
    if store is not None and cp is not None and not done:
        store.write(cp.seq, cp.hash, now())
    # Read everything back through the same checks.
    left = sum(len(_missing(name, led, old, new)) for name, led in ledgers.items())
    ok = left == 0 and (store is None or store.first() is not None)
    out("copied and verified" if ok else "COPY INCOMPLETE: run it again")
    return 0 if ok else 1
