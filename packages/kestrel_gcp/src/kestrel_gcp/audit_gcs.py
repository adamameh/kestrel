"""Append-only audit log on GCS.

* One object per entry, ``{prefix}{seq:012d}.json``, created with
  ``if_generation_match=0``: an existing entry is never overwritten. Writers hold
  only ``roles/storage.objectCreator`` (no delete, no overwrite); the bucket's
  retention policy blocks deletion even by project owners while it applies.
* Concurrent writers race for the next seq; the loser re-reads and retries, so the
  chain stays linear. If our own create timed out but landed, the stored bytes equal
  ours and the append counts as done.
* The head is discovered by probing (exponential then binary search) because
  entries are contiguous: seq n+1 is only written after seq n exists.
* Head checkpoints are create-only objects in the governance-ledger bucket, which only
  the governance service account can write (F03); ``verify_against_checkpoint`` checks
  the chain and that the checkpointed entry is still there unchanged.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Final, Protocol

from google.api_core import exceptions as gexc
from google.cloud import storage  # type: ignore[attr-defined]  # no py.typed
from pydantic import JsonValue

from kestrel_core.audit import GENESIS_HASH, AuditEntry, build_entry, verify_entries
from kestrel_core.clock import Clock
from kestrel_core.domain_types import ensure_utc
from kestrel_core.errors import AuditIntegrityError, AuditUnavailable

__all__ = [
    "Checkpoint",
    "GcsAuditLog",
    "GcsObjectStore",
    "HeadCheckpointStore",
    "ObjectStore",
    "verify_against_checkpoint",
]

MAX_APPEND_ATTEMPTS: Final = 20
CHECKPOINTS: Final = "heads/audit/"  # in the governance-ledger bucket (F03)


class ObjectStore(Protocol):
    def create(self, name: str, data: bytes) -> bool:
        """Create only if absent. False if an object with this name exists."""
        ...

    def read(self, name: str) -> bytes | None: ...

    def put(self, name: str, data: bytes) -> None:
        """Overwrite. Nothing on GCS uses it since F03 (checkpoints are create-only)."""
        ...


class GcsObjectStore:
    def __init__(self, bucket: storage.Bucket, *, timeout: float = 10.0) -> None:
        self._bucket = bucket
        self._timeout = timeout

    @classmethod
    def connect(cls, project: str, bucket: str) -> GcsObjectStore:
        return cls(storage.Client(project=project).bucket(bucket))

    def create(self, name: str, data: bytes) -> bool:
        try:
            self._bucket.blob(name).upload_from_string(
                data,
                content_type="application/json",
                if_generation_match=0,
                timeout=self._timeout,
            )
        except gexc.PreconditionFailed:
            return False
        except gexc.Forbidden:
            # A create-only account may be told "no permission to replace" before "already
            # exists". Only an object that is really there counts as existing.
            if self.read(name) is None:
                raise
            return False
        return True

    def read(self, name: str) -> bytes | None:
        try:
            data: bytes = self._bucket.blob(name).download_as_bytes(timeout=self._timeout)
        except gexc.NotFound:
            return None
        return data

    def put(self, name: str, data: bytes) -> None:
        self._bucket.blob(name).upload_from_string(
            data, content_type="application/json", timeout=self._timeout
        )


def _encode(e: AuditEntry) -> bytes:
    return json.dumps(e.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()


class GcsAuditLog:
    def __init__(self, objects: ObjectStore, clock: Clock, *, prefix: str = "entries/") -> None:
        if prefix and not prefix.endswith("/"):
            raise ValueError("prefix must end with '/'")
        self._objects = objects
        self._clock = clock
        self._prefix = prefix
        self._lock = threading.Lock()
        self._head: tuple[int, str] | None = None  # (seq, hash), lazily discovered

    def _name(self, seq: int) -> str:
        return f"{self._prefix}{seq:012d}.json"

    def _read_entry(self, seq: int) -> AuditEntry | None:
        raw = self._objects.read(self._name(seq))
        if raw is None:
            return None
        e = AuditEntry.model_validate_json(raw)
        if e.seq != seq:
            raise AuditIntegrityError(f"object for seq {seq} holds seq {e.seq}")
        return e

    def _exists(self, seq: int) -> bool:
        return self._objects.read(self._name(seq)) is not None

    def _discover_head(self, start: int) -> tuple[int, str]:
        """Largest seq >= start that exists (start must exist, or be 0)."""
        lo, step = start, 1
        while self._exists(lo + step):
            lo += step
            step *= 2
        hi = lo + step  # lo exists (or is 0), hi does not
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if self._exists(mid):
                lo = mid
            else:
                hi = mid
        if lo == 0:
            return 0, GENESIS_HASH
        e = self._read_entry(lo)
        if e is None:
            raise AuditIntegrityError(f"entry {lo} disappeared during head discovery")
        return lo, e.hash

    def _current_head(self) -> tuple[int, str]:
        start = self._head[0] if self._head else 0
        self._head = self._discover_head(start)
        return self._head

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
            seq, prev = self._head if self._head else self._current_head()
            for _ in range(MAX_APPEND_ATTEMPTS):
                entry = build_entry(
                    seq=seq + 1,
                    timestamp=self._clock.now(),
                    actor=actor,
                    action=action,
                    inputs=inputs,
                    outcome=outcome,
                    cost_usd=cost_usd,
                    prev_hash=prev,
                )
                data = _encode(entry)
                if self._objects.create(self._name(entry.seq), data):
                    self._head = (entry.seq, entry.hash)
                    return entry.model_copy(deep=True)
                existing = self._objects.read(self._name(entry.seq))
                if existing == data:  # our earlier attempt landed
                    self._head = (entry.seq, entry.hash)
                    return entry.model_copy(deep=True)
                seq, prev = self._current_head()  # another writer won; move on
            raise AuditUnavailable("audit append: too much contention")

    def entries(self, since_seq: int = 0) -> tuple[AuditEntry, ...]:
        """Entries after ``since_seq`` up to the discovered head. A missing object
        below the head is an integrity failure, not the end of the log."""
        with self._lock:
            head_seq = self._current_head()[0]
        out: list[AuditEntry] = []
        for seq in range(since_seq + 1, head_seq + 1):
            e = self._read_entry(seq)
            if e is None:
                raise AuditIntegrityError(f"entry {seq} is missing below head {head_seq}")
            out.append(e)
        return tuple(out)

    def head_hash(self) -> str:
        with self._lock:
            return self._current_head()[1]

    def verify_chain(self, expected_head: str | None = None) -> None:
        verify_entries(self.entries(), expected_head)


@dataclass(frozen=True)
class Checkpoint:
    seq: int
    hash: str
    written_at: str


class HeadCheckpointStore:
    """Head checkpoints of one audit chain, outside the log, where only governance can
    create (F03): one create-only object per checkpoint, numbered 1, 2, 3, ... under
    ``heads/audit/<chain>``. The number is not the entry's seq: checkpoints skip entries.
    Nothing is overwritten, and each audit chain (``entries/``, ``governance/``) has its own."""

    def __init__(self, objects: ObjectStore, chain: str) -> None:
        if chain.count("/") != 1 or not chain.endswith("/") or chain == "/":
            raise ValueError("chain must be the audit log prefix, e.g. 'entries/'")
        self._objects = objects
        self._prefix = f"{CHECKPOINTS}{chain}"

    def _get(self, n: int) -> Checkpoint | None:
        raw = self._objects.read(f"{self._prefix}{n:012d}.json")
        if raw is None:
            return None
        d = json.loads(raw)
        return Checkpoint(seq=int(d["seq"]), hash=str(d["hash"]), written_at=str(d["written_at"]))

    def _newest(self) -> tuple[int, Checkpoint | None]:
        n, last = 0, None
        while (cp := self._get(n + 1)) is not None:
            if last is not None and cp.seq <= last.seq:
                raise AuditIntegrityError(f"checkpoint {n + 1} goes back to entry {cp.seq}")
            n, last = n + 1, cp
        return n, last

    def first(self) -> Checkpoint | None:
        return self._get(1)

    def read(self) -> Checkpoint | None:
        return self._newest()[1]

    def write(self, seq: int, head: str, at: datetime) -> None:
        """Add a checkpoint. Repeating the newest one does nothing."""
        n, last = self._newest()
        if last is not None and seq <= last.seq:
            if (seq, head) == (last.seq, last.hash):
                return
            raise AuditIntegrityError(f"checkpoint at entry {seq} is not after entry {last.seq}")
        body = {"seq": seq, "hash": head, "written_at": ensure_utc(at).isoformat()}
        name = f"{self._prefix}{n + 1:012d}.json"
        if not self._objects.create(name, json.dumps(body, sort_keys=True).encode()):
            now = self._get(n + 1)  # our own create may have landed before a timeout
            if now is None or (now.seq, now.hash) != (seq, head):
                raise AuditIntegrityError(f"another run wrote checkpoint {n + 1}; run again")


def verify_against_checkpoint(log: GcsAuditLog, cp: Checkpoint | None) -> tuple[int, str]:
    """Verify the full chain and that the checkpointed entry is intact.

    Returns the current (seq, head). Tail loss after the last checkpoint is caught
    only by the next checkpoint (and prevented outright by the retention policy).
    """
    entries = log.entries()
    verify_entries(entries)
    if cp is not None:
        if cp.seq > len(entries):
            raise AuditIntegrityError(f"log has {len(entries)} entries; checkpoint at {cp.seq}")
        if cp.seq > 0 and entries[cp.seq - 1].hash != cp.hash:
            raise AuditIntegrityError(f"entry {cp.seq} does not match the checkpoint")
    if not entries:
        return 0, GENESIS_HASH
    return entries[-1].seq, entries[-1].hash
