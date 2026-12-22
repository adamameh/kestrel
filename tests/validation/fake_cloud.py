"""A fake GovernanceCloud for Phase 4E tests: buckets are in-memory object
stores (or a local directory for the holdout tree), and every access records
which identity opened which bucket."""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from kestrel_core.audit import InMemoryAuditLog
from kestrel_core.clock import FakeClock
from kestrel_validation import stores
from kestrel_validation.chain_store import MemoryObjects
from kestrel_validation.stores import StoreConfig

T0 = datetime(2026, 12, 21, 12, tzinfo=UTC)
GCS: dict[str, Any] = {
    "backend": "gcs", "project": "proj-test-1", "ledger_bucket": "ledger-b",
    "audit_bucket": "audit-b", "head_bucket": "head-b", "holdout_bucket": "holdout-b",
    "governance_sa": "kst-governance@proj-test-1.iam.gserviceaccount.com",
    "promotion_sa": "kst-promotion@proj-test-1.iam.gserviceaccount.com",
    "submissions_topic": "subs-t", "submissions_subscription": "subs-s",
    "impersonate": True, "approved_by": "test", "approved_on": "2026-12-21",
}  # fmt: skip


class FakeCloud:
    def __init__(self, holdout_dir: Path | None = None) -> None:
        self.buckets: dict[str, MemoryObjects] = {}
        self.opened: list[tuple[str, str]] = []
        self.audit = InMemoryAuditLog(FakeClock(T0))
        self.holdout_dir = holdout_dir
        self.before_download: Callable[[], None] = lambda: None

    def objects(self, _cfg: StoreConfig, bucket: str, role: str) -> MemoryObjects:
        self.opened.append((bucket, role))
        return self.buckets.setdefault(bucket, MemoryObjects())

    def audit_log(self, _cfg: StoreConfig) -> InMemoryAuditLog:
        return self.audit

    def download_tree(self, _cfg: StoreConfig, bucket: str, role: str, dest: Path) -> int:
        self.opened.append((bucket, role))
        self.before_download()
        if self.holdout_dir is None:
            raise FileNotFoundError("no holdout tree in this fake")
        n = 0
        for f in self.holdout_dir.rglob("*"):
            if f.is_file():
                d = dest / f.relative_to(self.holdout_dir)
                d.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, d)
                n += 1
        return n


def use_fake_cloud(tmp_path: Path, monkeypatch: Any, c: FakeCloud) -> Iterator[FakeCloud]:
    """Point the store config at a gcs config and install ``c`` for one test."""
    p = tmp_path / "stores-gcs.json"
    p.write_text(json.dumps(GCS))
    monkeypatch.setattr(stores, "STORES_PATH", p)
    stores.install_cloud(c)
    try:
        yield c
    finally:
        stores.install_cloud(None)
