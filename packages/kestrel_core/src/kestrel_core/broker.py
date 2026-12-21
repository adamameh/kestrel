"""Broker adapter interface (read-only until Phase 8).

Today the interface has ONE read method: the account snapshot. Position and order
reads, and order methods (submit bracket with ``client_order_id``, cancel), are added
in Phase 8 with the executor, when the repo-wide guard against order/position
endpoints in shipped code (tests/ingest/test_ingest_isolation.py) is revised with the
owner. Only the executor may implement or call order methods (hard rule 4).

Implementations: ``AlpacaPaperAdapter`` (services/executor), paper host only. Any
other broker is documentation only until Phase 11 (docs/BROKER_IBKR.md).

Broker data is the source of truth for reconciliation, so parsing is strict: a
missing or malformed field raises ``BrokerDataError`` and the caller must treat it as
ambiguity (no new entries; hard rule 8).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "AccountSnapshot",
    "BrokerAdapter",
    "BrokerDataError",
]


class BrokerDataError(RuntimeError):
    """Broker response missing a field or malformed. Treat as ambiguity."""


class AccountSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    equity: Decimal
    cash: Decimal
    buying_power: Decimal = Field(ge=0)
    status: str = Field(min_length=1, max_length=64)
    trading_blocked: bool


class BrokerAdapter(Protocol):
    """Read-only broker view. It cannot see or touch orders or positions."""

    def get_account(self) -> AccountSnapshot: ...
