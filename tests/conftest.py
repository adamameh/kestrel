"""Every test defaults to the LOCAL governance store backend (the committed
config/governance/stores.json is gcs, which refuses without the governance
cloud wiring). Phase 4E tests that need gcs install a fake cloud themselves."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kestrel_core.redaction import forget_secrets
from kestrel_validation import stores

LOCAL_STORES = {"backend": "local", "approved_by": "test-fixture", "approved_on": "2026-12-21"}


@pytest.fixture(autouse=True)
def _no_registered_secrets() -> None:
    """A fake secret one test loads must not redact another test's output."""
    forget_secrets()


@pytest.fixture(autouse=True)
def local_stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    p = tmp_path / "stores-local.json"
    p.write_text(json.dumps(LOCAL_STORES))
    monkeypatch.setattr(stores, "STORES_PATH", p)
    return p
