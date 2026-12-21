"""Thin document-store seam over Firestore so the stores can be tested with a fake.

Only what the safety stores need: point reads with a timeout, create-only writes,
an equality query, and serializable read-then-write transactions.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol, TypeVar

from google.api_core import exceptions as gexc
from google.cloud import firestore
from google.cloud.firestore_v1.base_query import FieldFilter

__all__ = ["DocStore", "FirestoreDocStore", "Txn", "check_id"]

T = TypeVar("T")
Doc = dict[str, Any]


def check_id(part: str) -> str:
    """Reject ids that would change the document path."""
    if not part or "/" in part or part in {".", ".."} or part.startswith("__"):
        raise ValueError(f"invalid document id: {part!r}")
    return part


class Txn(Protocol):
    def get(self, path: str) -> Doc | None: ...

    def set(self, path: str, data: Doc) -> None: ...


class DocStore(Protocol):
    def get(self, path: str, *, timeout: float) -> Doc | None: ...

    def set(self, path: str, data: Doc, *, timeout: float) -> None: ...

    def create(self, path: str, data: Doc, *, timeout: float) -> bool:
        """Write only if absent. False if the document already exists."""
        ...

    def query_eq(self, collection: str, field: str, value: Any, *, timeout: float) -> list[Doc]: ...

    def run_transaction(self, fn: Callable[[Txn], T]) -> T:
        """Run ``fn`` serializably; retried on contention, so ``fn`` must be pure
        apart from its reads and writes through the transaction."""
        ...


class _FsTxn:
    def __init__(self, client: firestore.Client, txn: Any, timeout: float) -> None:
        self._client = client
        self._txn = txn
        self._timeout = timeout

    def get(self, path: str) -> Doc | None:
        snap = self._client.document(path).get(transaction=self._txn, timeout=self._timeout)
        return snap.to_dict() if snap.exists else None

    def set(self, path: str, data: Doc) -> None:
        self._txn.set(self._client.document(path), data)


class FirestoreDocStore:
    """Real adapter. ``database`` names the Firestore database (e.g. kestrel-control)."""

    def __init__(
        self,
        client: firestore.Client,
        *,
        max_attempts: int = 5,
        txn_timeout: float = 5.0,
    ) -> None:
        self._client = client
        self._attempts = max_attempts
        self._txn_timeout = txn_timeout

    @classmethod
    def connect(cls, project: str, database: str) -> FirestoreDocStore:
        return cls(firestore.Client(project=project, database=database))

    def get(self, path: str, *, timeout: float) -> Doc | None:
        # retry=None: one bounded attempt; callers fail closed on any error.
        snap = self._client.document(path).get(retry=None, timeout=timeout)
        return snap.to_dict() if snap.exists else None

    def set(self, path: str, data: Doc, *, timeout: float) -> None:
        self._client.document(path).set(data, timeout=timeout)

    def create(self, path: str, data: Doc, *, timeout: float) -> bool:
        try:
            self._client.document(path).create(data, timeout=timeout)
        except gexc.Conflict:  # AlreadyExists (409)
            return False
        return True

    def query_eq(self, collection: str, field: str, value: Any, *, timeout: float) -> list[Doc]:
        q = self._client.collection(collection).where(filter=FieldFilter(field, "==", value))
        return [d.to_dict() or {} for d in q.stream(timeout=timeout)]

    def run_transaction(self, fn: Callable[[Txn], T]) -> T:
        txn = self._client.transaction(max_attempts=self._attempts)
        timeout = self._txn_timeout

        @firestore.transactional
        def _run(transaction: Any) -> T:
            return fn(_FsTxn(self._client, transaction, timeout))

        result: T = _run(txn)
        return result
