"""Every validation test gets its own governance registry directory (the real
one is data/trials/; tests must never write there) and its own weekly trial cap
file (the real one is config/governance/trial_cap.json)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kestrel_validation import trials

# Large enough that the Phase 4B tests never hit it; cap tests write their own.
TEST_CAP = {"weekly_global": 10_000, "weekly_per_family": 10_000,
            "approved_by": "test-fixture", "set_on": "2026-12-21"}  # fmt: skip


@pytest.fixture(autouse=True)
def governance_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = tmp_path / "governance"
    monkeypatch.setattr(trials, "GOVERNANCE_DIR", d)
    cap = tmp_path / "trial_cap.json"
    cap.write_text(json.dumps(TEST_CAP))
    monkeypatch.setattr(trials, "CAP_PATH", cap)
    return d
