"""The committed ladder reports (needed by the official ledger's init) are exactly the
owner's four runs and carry only information from before the sealed holdout."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from kestrel_lake.holdout import load_policy

REPORTS = Path(__file__).resolve().parents[2] / "config" / "governance" / "ladder_reports"
SHA256 = {
    "ladder-prob_up-20261222T235206Z.json":
        "00a2aa51fbe15f5c5cfcb9300c9dd04d7ee57ec5c85d5cae17eb6b5553c0db83",
    "ladder-prob_up-20261223T024138Z.json":
        "297577f1a64340c442cc6609819a459c453c53f329331ce152be961e7e7097cd",
    "ladder-variance-20261222T235206Z.json":
        "3f8b1a421417bc63ffc6b6c38dc064be77727c80aa1c00dd53b3bbbabe641c3d",
    "ladder-variance-20261223T024138Z.json":
        "1a69f7a846d70f4c6c2e47e6154187b6af946bf705c444e086a4828f5783a3cc",
}  # fmt: skip


def test_exactly_the_four_recorded_reports_unchanged() -> None:
    found = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in REPORTS.iterdir()}
    assert found == SHA256


@pytest.mark.parametrize("name", sorted(SHA256))
def test_a_report_names_no_date_in_or_after_the_holdout(name: str) -> None:
    text = (REPORTS / name).read_text()
    sealed = load_policy().holdout_start.isoformat()
    assert sealed == "2025-06-18"
    assert json.loads(text)["last_day"] < sealed
    assert max(re.findall(r"\d{4}-\d{2}-\d{2}", text)) < sealed
