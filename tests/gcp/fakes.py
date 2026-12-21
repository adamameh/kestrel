"""In-memory fakes for the Firestore and GCS seams (no network, no cloud).

``FakeDocStore`` models a serializable transaction with optimistic concurrency:
reads record a document version; commit succeeds only if every read version is
unchanged, else the transaction is retried (like Firestore's ABORTED + retry).
``before_commit`` lets a test pause a transaction between its reads and its commit
to force an interleaving.
"""

from __future__ import annotations

import copy
import threading
from collections.abc import Callable
from typing import Any, TypeVar

from kestrel_core.kill_switch import KillSwitchStore
from kestrel_gcp.stores import FirestoreKillSwitchStore

T = TypeVar("T")
Doc = dict[str, Any]


class TxnAborted(Exception):  # noqa: N818 - mirrors Firestore ABORTED
    pass


class _FakeTxn:
    def __init__(self, store: FakeDocStore) -> None:
        self._store = store
        self.reads: dict[str, int] = {}
        self.writes: dict[str, Doc] = {}

    def get(self, path: str) -> Doc | None:
        if path in self.writes:
            return copy.deepcopy(self.writes[path])
        version, data = self._store.snapshot(path)
        self.reads.setdefault(path, version)
        return data

    def set(self, path: str, data: Doc) -> None:
        self.writes[path] = copy.deepcopy(data)


class FakeDocStore:
    def __init__(self, *, max_attempts: int = 5) -> None:
        self._docs: dict[str, tuple[int, Doc]] = {}
        self._lock = threading.Lock()
        self.max_attempts = max_attempts
        self.fail: Exception | None = None  # raised by every call (outage/timeout)
        self.before_commit: Callable[[], None] | None = None
        self.conflicts = 0
        self.timeouts_seen: list[float] = []

    # test helpers
    def snapshot(self, path: str) -> tuple[int, Doc | None]:
        with self._lock:
            v = self._docs.get(path)
        return (0, None) if v is None else (v[0], copy.deepcopy(v[1]))

    def raw_put(self, path: str, data: Doc) -> None:
        with self._lock:
            ver = self._docs.get(path, (0, {}))[0]
            self._docs[path] = (ver + 1, copy.deepcopy(data))

    def _check(self) -> None:
        if self.fail is not None:
            raise self.fail

    # DocStore
    def get(self, path: str, *, timeout: float) -> Doc | None:
        self.timeouts_seen.append(timeout)
        self._check()
        return self.snapshot(path)[1]

    def set(self, path: str, data: Doc, *, timeout: float) -> None:
        self.timeouts_seen.append(timeout)
        self._check()
        self.raw_put(path, data)

    def create(self, path: str, data: Doc, *, timeout: float) -> bool:
        self.timeouts_seen.append(timeout)
        self._check()
        with self._lock:
            if path in self._docs:
                return False
            self._docs[path] = (1, copy.deepcopy(data))
            return True

    def query_eq(self, collection: str, field: str, value: Any, *, timeout: float) -> list[Doc]:
        self.timeouts_seen.append(timeout)
        self._check()
        prefix = collection + "/"
        with self._lock:
            return [
                copy.deepcopy(d)
                for p, (_, d) in self._docs.items()
                if p.startswith(prefix) and "/" not in p[len(prefix) :] and d.get(field) == value
            ]

    def run_transaction(self, fn: Callable[[Any], T]) -> T:
        for _ in range(self.max_attempts):
            self._check()
            txn = _FakeTxn(self)
            result = fn(txn)
            if self.before_commit is not None:
                self.before_commit()
            with self._lock:
                if all(self._docs.get(p, (0, {}))[0] == v for p, v in txn.reads.items()):
                    for p, d in txn.writes.items():
                        ver = self._docs.get(p, (0, {}))[0]
                        self._docs[p] = (ver + 1, d)
                    return result
                self.conflicts += 1
        raise TxnAborted("transaction contention: too many attempts")


class FakeObjectStore:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self._lock = threading.Lock()
        self.fail: Exception | None = None
        self.before_create: Callable[[str], None] | None = None
        self.creates = 0

    def create(self, name: str, data: bytes) -> bool:
        if self.fail is not None:
            raise self.fail
        if self.before_create is not None:
            self.before_create(name)
        with self._lock:
            self.creates += 1
            if name in self.objects:
                return False
            self.objects[name] = data
            return True

    def read(self, name: str) -> bytes | None:
        if self.fail is not None:
            raise self.fail
        with self._lock:
            return self.objects.get(name)

    def put(self, name: str, data: bytes) -> None:
        if self.fail is not None:
            raise self.fail
        with self._lock:
            self.objects[name] = data


class FirestoreKillSwitchFake(FirestoreKillSwitchStore):
    """Firestore store on a fake, with the same ``fail_reads`` knob as the in-memory one."""

    def __init__(self, initial: dict[str, bool] | None = None) -> None:
        self.docs = FakeDocStore()
        super().__init__(self.docs)
        for scope, halted in (initial or {}).items():
            self.set(scope, halted)

    @property
    def fail_reads(self) -> bool:
        return self.docs.fail is not None

    @fail_reads.setter
    def fail_reads(self, value: bool) -> None:
        self.docs.fail = ConnectionError("firestore unavailable (simulated)") if value else None


def _is_store(_: KillSwitchStore) -> None:  # static check: the fake satisfies the protocol
    pass


_is_store(FirestoreKillSwitchFake())
