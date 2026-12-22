"""The governance job's cloud wiring (Phase 4E).

``GcpGovernanceCloud`` is installed by the governance job entry point
(``kestrel_validation.stores.install_cloud``). Every bucket is opened AS a named
service account: governance for the trial registry, gate ledger, head checkpoints
and audit mirror; promotion for the sealed holdout. Locally the owner's ADC
impersonates them (``impersonate: true`` in config/governance/stores.json).
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from google.cloud import storage  # type: ignore[attr-defined]  # no py.typed

from kestrel_core.clock import SystemClock
from kestrel_gcp.audit_gcs import GcsAuditLog, GcsObjectStore
from kestrel_gcp.identity import assert_identity, credentials_for

if TYPE_CHECKING:
    from kestrel_validation.stores import Role, StoreConfig

__all__ = ["GcpGovernanceCloud"]


# Its own chain: the IAM Condition lets kst-governance create only here (4E).
GOVERNANCE_AUDIT_PREFIX = "governance/"


class GcpGovernanceCloud:
    """Every client is checked to act as the role's service account before use,
    with or without impersonation (review: impersonate=false used ambient ADC
    unchecked, so one identity could hold both roles)."""

    def __init__(self) -> None:
        self._clients: dict[str, storage.Client] = {}

    def _client(self, cfg: StoreConfig, role: Role) -> storage.Client:
        if cfg.project is None:
            raise ValueError("no project configured")
        want = cfg.identity(role)
        if want not in self._clients:
            creds = credentials_for(want if cfg.impersonate else None)
            assert_identity(creds, want)
            self._clients[want] = storage.Client(project=cfg.project, credentials=creds)
        return self._clients[want]

    def objects(self, cfg: StoreConfig, bucket: str, role: Role) -> GcsObjectStore:
        return GcsObjectStore(self._client(cfg, role).bucket(bucket))

    def audit_log(self, cfg: StoreConfig) -> GcsAuditLog:
        return GcsAuditLog(
            self.objects(cfg, cfg.bucket("audit"), "governance"),
            SystemClock(),
            prefix=GOVERNANCE_AUDIT_PREFIX,
        )

    def download_tree(self, cfg: StoreConfig, bucket: str, role: Role, dest: Path) -> int:
        client = self._client(cfg, role)
        root = dest.resolve()
        n = 0
        for blob in client.list_blobs(bucket):
            if blob.name.endswith("/"):
                continue
            path = (root / blob.name).resolve()
            if not path.is_relative_to(root):
                raise ValueError(f"object name escapes the destination: {blob.name!r}")
            path.parent.mkdir(parents=True, exist_ok=True)
            blob.download_to_filename(str(path))
            n += 1
        return n
