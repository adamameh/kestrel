"""Append-only hash-chained ledgers on an object store (Phase 4E).

Used for the trial registry and the gate ledger in the governance-owned GCS
bucket. Cloud-free: it takes any ``Objects`` (kestrel_gcp.GcsObjectStore in
production, an in-memory fake in tests).

* One object per entry, ``{prefix}{seq:012d}.json``, created only if absent
  (``if_generation_match=0`` on GCS). Only the governance service account can
  create objects in the bucket (objectCreator: no overwrite, no delete) and the
  bucket's retention policy blocks deletion by anyone while it applies.
* Concurrent appenders race for seq n+1; the loser re-reads, re-runs every check
  on the new state, and retries. An append that timed out but landed (stored
  bytes equal ours) counts as done.
* Entries are immutable once created, so verified entries are cached; every read
  still re-discovers the head, re-checks that the last cached object is present
  and unchanged, and re-verifies the whole chain.
* The head is anchored outside the chain (``HeadAnchor``): one create-only checkpoint
  object per entry under ``heads/`` in the same bucket, written after each append
  (``AppendOnlyAnchor``, F03). Every append is also mirrored to the audit log by the
  caller.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Final, Protocol

from pydantic import BaseModel

from kestrel_core.domain_types import ensure_utc

__all__ = [
    "AppendOnlyAnchor",
    "CheckpointAnchor",
    "HeadAnchor",
    "MemoryObjects",
    "ObjectChainStore",
    "Objects",
]

MAX_APPEND_ATTEMPTS: Final = 20


class Objects(Protocol):
    def create(self, name: str, data: bytes) -> bool:
        """Create only if absent. False if an object with this name exists."""
        ...

    def read(self, name: str) -> bytes | None: ...

    def put(self, name: str, data: bytes) -> None:
        """Overwrite (the local rehearsal's checkpoint only; nothing on GCS, F03)."""
        ...


class MemoryObjects:
    """In-memory ``Objects`` for tests (and for the impersonation-free unit tests)."""

    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}
        self._lock = threading.Lock()

    def create(self, name: str, data: bytes) -> bool:
        with self._lock:
            if name in self.data:
                return False
            self.data[name] = data
            return True

    def read(self, name: str) -> bytes | None:
        with self._lock:
            return self.data.get(name)

    def put(self, name: str, data: bytes) -> None:
        with self._lock:
            self.data[name] = data


class ObjectChainStore[E: BaseModel]:
    """Implements the LedgerStore / GateLedger protocols (entries + append)."""

    def __init__(
        self,
        objects: Objects,
        *,
        prefix: str,
        model: type[E],
        verify: Callable[[Sequence[E]], None],
        integrity_error: type[Exception],
    ) -> None:
        if not prefix.endswith("/"):
            raise ValueError("prefix must end with '/'")
        self._objects = objects
        self._prefix = prefix
        self._model = model
        self._verify = verify
        self._err = integrity_error
        self._lock = threading.RLock()
        self._cache: list[E] = []
        self._raw: list[bytes] = []

    def _name(self, seq: int) -> str:
        return f"{self._prefix}{seq:012d}.json"

    @staticmethod
    def _encode(e: BaseModel) -> bytes:
        return json.dumps(e.model_dump(mode="json"), sort_keys=True,
                          separators=(",", ":")).encode()  # fmt: skip

    def _parse(self, seq: int, raw: bytes) -> E:
        e = self._model.model_validate_json(raw)
        if e.seq != seq:  # type: ignore[attr-defined]
            raise self._err(f"object for seq {seq} holds seq {e.seq}")  # type: ignore[attr-defined]
        return e

    def _refresh(self) -> list[E]:
        n = len(self._cache)
        if n and self._objects.read(self._name(n)) != self._raw[-1]:
            raise self._err(f"ledger object {n} changed or disappeared")
        seq = n + 1
        while (raw := self._objects.read(self._name(seq))) is not None:
            self._cache.append(self._parse(seq, raw))
            self._raw.append(raw)
            seq += 1
        try:
            self._verify(self._cache)
        except Exception:
            self._cache, self._raw = [], []  # never keep a cache that failed
            raise
        return list(self._cache)

    def entries(self) -> list[E]:
        with self._lock:
            return self._refresh()

    def append(self, build: Callable[[Sequence[E]], E], on_commit: Callable[[E], None]) -> E:
        with self._lock:
            for _ in range(MAX_APPEND_ATTEMPTS):
                entry = build(self._refresh())
                data = self._encode(entry)
                seq: int = entry.seq  # type: ignore[attr-defined]
                if self._objects.create(self._name(seq), data) or (
                    self._objects.read(self._name(seq)) == data  # our earlier try landed
                ):
                    self._refresh()
                    on_commit(entry)
                    return entry
                # another appender won seq; re-read and re-run every check
            raise self._err("ledger append: too much contention")


class HeadAnchor(Protocol):
    def read(self) -> str | None:
        """Last committed head hash, None if nothing was ever appended."""
        ...

    def write(self, seq: int, head: str, at: datetime) -> None: ...


class CheckpointAnchor:
    """One checkpoint object, overwritten in place: the local rehearsal, and reading the
    pre-F03 checkpoints (scripts/copy_heads.py). Never written on GCS."""

    def __init__(self, objects: Objects, name: str) -> None:
        self._objects = objects
        self._name = name

    def read(self) -> str | None:
        raw = self._objects.read(self._name)
        if raw is None:
            return None
        h = json.loads(raw).get("hash")
        if not isinstance(h, str):
            raise ValueError(f"checkpoint {self._name} has no hash")
        return h

    def position(self) -> tuple[int, str] | None:
        """(seq, hash) of the checkpoint, None if there is none."""
        raw = self._objects.read(self._name)
        return None if raw is None else _position(self._name, raw)

    def write(self, seq: int, head: str, at: datetime) -> None:
        body = {"seq": seq, "hash": head, "written_at": ensure_utc(at).isoformat()}
        self._objects.put(self._name, json.dumps(body, sort_keys=True).encode())


def _position(name: str, raw: bytes) -> tuple[int, str]:
    body = json.loads(raw)
    seq, h = body.get("seq"), body.get("hash")
    if type(seq) is not int or seq < 1 or not isinstance(h, str):
        raise ValueError(f"checkpoint {name} is malformed")
    return seq, h


class AppendOnlyAnchor:
    """One create-only checkpoint object per entry, ``{prefix}{seq:012d}.json``
    (Phase 5A.2b for the forecast ledger, F03 for trials and gates). Nothing is ever
    overwritten, so it needs no more than objectCreator, and a retention policy can
    cover it. ``write`` refuses to leave a gap, so the newest checkpoint is found by probing."""

    def __init__(self, objects: Objects, prefix: str) -> None:
        if not prefix.endswith("/"):
            raise ValueError("prefix must end with '/'")
        self._objects = objects
        self._prefix = prefix
        self._seen = 0  # highest checkpoint seen by this process

    def _name(self, seq: int) -> str:
        return f"{self._prefix}{seq:012d}.json"

    def _exists(self, seq: int) -> bool:
        return self._objects.read(self._name(seq)) is not None

    def position(self) -> tuple[int, str] | None:
        lo, step = self._seen, 1
        while self._exists(lo + step):
            lo += step
            step *= 2
        hi = lo + step
        while hi - lo > 1:
            mid = (lo + hi) // 2
            lo, hi = (mid, hi) if self._exists(mid) else (lo, mid)
        if lo == 0:
            return None
        raw = self._objects.read(self._name(lo))
        if raw is None:
            raise ValueError(f"checkpoint {lo} disappeared")
        seq, h = _position(self._name(lo), raw)
        if seq != lo:
            raise ValueError(f"checkpoint object {lo} holds seq {seq}")
        self._seen = lo
        return seq, h

    def read(self) -> str | None:
        at = self.position()
        return None if at is None else at[1]

    def write(self, seq: int, head: str, at: datetime) -> None:
        if seq < 1 or (seq > 1 and not self._exists(seq - 1)):
            raise ValueError(f"checkpoint {seq} would leave a gap")
        body = {"seq": seq, "hash": head, "written_at": ensure_utc(at).isoformat()}
        if self._objects.create(self._name(seq), json.dumps(body, sort_keys=True).encode()):
            return
        raw = self._objects.read(self._name(seq))
        if raw is None or _position(self._name(seq), raw) != (seq, head):
            raise ValueError(f"checkpoint {seq} already exists with another hash")
