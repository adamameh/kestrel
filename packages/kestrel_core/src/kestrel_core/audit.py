"""Append-only audit log.

The interface has exactly three operations: append, read, verify. There is no
update, delete, or truncate API. Each entry is frozen and carries
``hash = sha256(canonical_json(entry without hash))`` where the payload includes the
previous entry's hash, so any edit, reorder, or deletion in the middle breaks
``verify_chain()``. Removal of the *tail* is only detectable against a head hash
stored elsewhere (see docs/DECISIONS.md); pass it as ``expected_head``.

Input values under secret-looking keys are redacted before hashing (hard rule 2).
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, Final, Protocol

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from kestrel_core.clock import Clock
from kestrel_core.domain_types import UtcDatetime
from kestrel_core.errors import AuditIntegrityError

__all__ = [
    "GENESIS_HASH",
    "AuditEntry",
    "AuditLog",
    "InMemoryAuditLog",
    "build_entry",
    "redact",
    "verify_entries",
]

GENESIS_HASH: Final = "0" * 64
REDACTED: Final = "[REDACTED]"
_SECRET_KEY_RE: Final = re.compile(
    r"(secret|token|password|passwd|api[_-]?key|authorization|credential|private[_-]?key)",
    re.IGNORECASE,
)


class AuditEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seq: int = Field(ge=1)
    timestamp: UtcDatetime
    actor: str = Field(min_length=1, max_length=128)
    action: str = Field(min_length=1, max_length=128)
    inputs: dict[str, JsonValue]
    outcome: str = Field(min_length=1, max_length=256)
    cost_usd: Decimal = Field(ge=0)
    prev_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    hash: str = Field(pattern=r"^[0-9a-f]{64}$")

    def compute_hash(self) -> str:
        return _hash_payload(self.model_dump(mode="json", exclude={"hash"}))


def _hash_payload(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def redact(value: JsonValue) -> JsonValue:
    """Deep-copy ``value`` with values under secret-looking keys replaced."""
    if isinstance(value, dict):
        return {k: (REDACTED if _SECRET_KEY_RE.search(k) else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


def build_entry(  # noqa: PLR0913 - one field per argument
    *,
    seq: int,
    timestamp: datetime,
    actor: str,
    action: str,
    inputs: Mapping[str, JsonValue],
    outcome: str,
    cost_usd: Decimal,
    prev_hash: str,
) -> AuditEntry:
    """Redact, validate and hash one entry. Shared by every sink (one code path)."""
    clean = {k: (REDACTED if _SECRET_KEY_RE.search(k) else redact(v)) for k, v in inputs.items()}
    tmp = AuditEntry.model_validate(
        {
            "seq": seq,
            "timestamp": timestamp,
            "actor": actor,
            "action": action,
            "inputs": clean,
            "outcome": outcome,
            "cost_usd": cost_usd,
            "prev_hash": prev_hash,
            "hash": GENESIS_HASH,
        }
    )
    return tmp.model_copy(update={"hash": tmp.compute_hash()})


def verify_entries(entries: Sequence[AuditEntry], expected_head: str | None = None) -> None:
    """Verify a chain read from any sink, starting at genesis."""
    prev = GENESIS_HASH
    for i, e in enumerate(entries, start=1):
        if e.seq != i:
            raise AuditIntegrityError(f"sequence gap at position {i}")
        if e.prev_hash != prev:
            raise AuditIntegrityError(f"broken link at seq {e.seq}")
        if e.compute_hash() != e.hash:
            raise AuditIntegrityError(f"content hash mismatch at seq {e.seq}")
        prev = e.hash
    if expected_head is not None and prev != expected_head:
        raise AuditIntegrityError("head hash does not match the externally stored head")


class AuditLog(Protocol):
    def append(
        self,
        *,
        actor: str,
        action: str,
        inputs: Mapping[str, JsonValue],
        outcome: str,
        cost_usd: Decimal = ...,
    ) -> AuditEntry: ...

    def entries(self, since_seq: int = 0) -> Sequence[AuditEntry]: ...

    def head_hash(self) -> str: ...

    def verify_chain(self, expected_head: str | None = None) -> None: ...


class InMemoryAuditLog:
    """Reference implementation. Real immutability comes from storage, not Python."""

    __slots__ = ("_clock", "_entries", "_lock")

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._entries: list[AuditEntry] = []
        self._lock = threading.Lock()

    def __len__(self) -> int:
        return len(self._entries)

    def append(
        self,
        *,
        actor: str,
        action: str,
        inputs: Mapping[str, JsonValue],
        outcome: str,
        cost_usd: Decimal = Decimal(0),
    ) -> AuditEntry:
        with self._lock:
            prev = self._entries[-1].hash if self._entries else GENESIS_HASH
            entry = build_entry(
                seq=len(self._entries) + 1,
                timestamp=self._clock.now(),
                actor=actor,
                action=action,
                inputs=inputs,
                outcome=outcome,
                cost_usd=cost_usd,
                prev_hash=prev,
            )
            self._entries.append(entry)
            return entry.model_copy(deep=True)

    def entries(self, since_seq: int = 0) -> tuple[AuditEntry, ...]:
        with self._lock:
            return tuple(e.model_copy(deep=True) for e in self._entries if e.seq > since_seq)

    def head_hash(self) -> str:
        with self._lock:
            return self._entries[-1].hash if self._entries else GENESIS_HASH

    def verify_chain(self, expected_head: str | None = None) -> None:
        with self._lock:
            entries = list(self._entries)
        verify_entries(entries, expected_head)
