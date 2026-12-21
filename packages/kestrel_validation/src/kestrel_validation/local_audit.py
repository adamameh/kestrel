"""Local append-only JSONL audit sink for operator CLI runs (Phase 4B, no cloud).

Uses ``kestrel_core.audit.build_entry`` (one code path for redaction and hashing)
and re-verifies the chain on every append. Replaced by the GCS audit sink when the
harness runs in the cloud.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Mapping
from decimal import Decimal
from pathlib import Path

from pydantic import JsonValue

from kestrel_core.audit import GENESIS_HASH, AuditEntry, build_entry, verify_entries
from kestrel_core.clock import Clock

__all__ = ["JsonlAuditLog"]


class JsonlAuditLog:
    def __init__(self, path: Path, clock: Clock) -> None:
        self._path = path
        self._clock = clock
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)

    def _read(self) -> list[AuditEntry]:
        lines = self._path.read_text(encoding="utf-8").splitlines()
        out = [AuditEntry.model_validate_json(x) for x in lines]
        verify_entries(out)
        return out

    def append(
        self,
        *,
        actor: str,
        action: str,
        inputs: Mapping[str, JsonValue],
        outcome: str,
        cost_usd: Decimal = Decimal(0),
    ) -> AuditEntry:
        with self._path.open("a", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                cur = self._read()
                entry = build_entry(
                    seq=len(cur) + 1, timestamp=self._clock.now(), actor=actor, action=action,
                    inputs=inputs, outcome=outcome, cost_usd=cost_usd,
                    prev_hash=cur[-1].hash if cur else GENESIS_HASH,
                )  # fmt: skip
                fh.write(entry.model_dump_json() + "\n")
                fh.flush()
                os.fsync(fh.fileno())
                return entry
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def entries(self, since_seq: int = 0) -> tuple[AuditEntry, ...]:
        return tuple(e for e in self._read() if e.seq > since_seq)

    def head_hash(self) -> str:
        cur = self._read()
        return cur[-1].hash if cur else GENESIS_HASH

    def verify_chain(self, expected_head: str | None = None) -> None:
        verify_entries(self._read(), expected_head)
