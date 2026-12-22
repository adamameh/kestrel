"""The run-config hash a gate pass is bound to (Phase 4D, owner).

A strategy validated at one size, risk-bucket map, leverage and cost model may
only run PAPER_AUTO with exactly those: the GateRecord, the paper_auto_enable
approval and the alert/executor check all compare this one hash. One function, so
the validation job and the executor compute it the same way.
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal

from kestrel_core.risk import RiskBucketConfig

__all__ = ["run_config_hash"]


def run_config_hash(
    *,
    starting_equity: Decimal,
    risk: RiskBucketConfig,
    max_gross_leverage: Decimal,
    cost_hash: str,
) -> str:
    if not cost_hash:
        raise ValueError("cost_hash is required")
    body = {
        "starting_equity": str(starting_equity),
        "max_gross_leverage": str(max_gross_leverage),
        "risk": risk.model_dump(mode="json"),
        "cost_hash": cost_hash,
    }
    blob = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode()).hexdigest()
