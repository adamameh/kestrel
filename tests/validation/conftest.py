"""Every validation test gets its own governance registry directory (the real
one is data/trials/; tests must never write there) and its own weekly trial cap
file (the real one is config/governance/trial_cap.json). Phase 4D: also its own
gate ledger directory, gate config, lake root and approved cost file, so no test
reads or writes data/gates/, data/lake/ or the owner's config files."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from kestrel_core.clock import FakeClock
from kestrel_validation import gates, promotion, trials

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


# Phase 4D test thresholds. The owner's values (config/governance/gates.json) are
# pinned in test_gates_ledger.py; these are scaled to the small synthetic worlds:
# fewer trades, nulls, paths and common sessions, the same rules otherwise.
TEST_GATES = {
    "dsr_min": 0.95, "pbo_max": 0.20, "pbo_blocks": 10, "pbo_min_variants": 8,
    "pbo_min_proposed": 4, "cost_stress": 2,
    "min_independent_trades": 60, "min_corr_sessions": 20, "mc_max_drawdown": 0.15,
    "mc_block_sizes": [5, 10, 20], "mc_min_paths": 200, "min_full_years": 5,
    "min_positive_year_share": 0.70, "max_best_year_share": 0.40, "null_p_max": 0.05,
    "null_min_n": 20, "null_drop_rate_max": 0.05, "perturbation_cliff_max": 0.50,
    "corr_max_abs": 0.50, "corr_min_overlap": 40, "holdout_min_trades": 30,
    "holdout_sharpe_ratio_min": 0.25, "paper_auto_approval_max_days": 30,
    "approved_by": "owner", "approved_on": "2026-12-21",
}  # fmt: skip


@pytest.fixture(autouse=True)
def gate_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(gates, "GATES_DIR", tmp_path / "gates")
    cfg = tmp_path / "gates.json"
    cfg.write_text(json.dumps(TEST_GATES))
    monkeypatch.setattr(gates, "GATES_PATH", cfg)
    monkeypatch.setattr(promotion, "LAKE_ROOT", tmp_path / "lake")
    monkeypatch.setattr(promotion, "COSTS_PATH", tmp_path / "approved_costs.json")
    # Approval ages are judged on this clock (fixture approvals are decided 2026-12-21).
    monkeypatch.setattr(promotion, "CLOCK", FakeClock(datetime(2026, 12, 21, 12, tzinfo=UTC)))
    return cfg
