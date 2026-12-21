"""Every validation test gets its own governance registry directory (the real
one is data/trials/; tests must never write there)."""

from __future__ import annotations

from pathlib import Path

import pytest

from kestrel_validation import trials


@pytest.fixture(autouse=True)
def governance_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "governance"
    monkeypatch.setattr(trials, "GOVERNANCE_DIR", d)
    return d
