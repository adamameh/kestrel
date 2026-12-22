"""The run-config hash a gate pass is bound to (Phase 4D, owner).

Owner decision (2026-12-21): sizing uses LIVE equity, so equity is not in the
hash; everything else that shapes sizing and P&L must match what was validated:
risk fraction, risk buckets, max gross leverage and the cost model. The
GateRecord, the paper_auto_enable approval and the alert/executor check all
compare this one hash. One function, so the validation job and the executor
(Phase 8: computed from what it actually sizes with) agree.
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal

from kestrel_core.risk import RiskBucketConfig

__all__ = ["run_config_hash"]


def run_config_hash(
    *,
    risk_fraction: Decimal,
    risk: RiskBucketConfig,
    max_gross_leverage: Decimal,
    cost_hash: str,
) -> str:
    if not cost_hash:
        raise ValueError("cost_hash is required")
    body = {
        "risk_fraction": str(risk_fraction),
        "max_gross_leverage": str(max_gross_leverage),
        "risk": risk.model_dump(mode="json"),
        "cost_hash": cost_hash,
    }
    blob = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode()).hexdigest()
