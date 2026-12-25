"""Parquet schemas of the lake tables that readers depend on.

Owned here so the writer (``kestrel_ingest``) and every reader agree on one
definition. Bars keep their schema in ``kestrel_ingest.bars`` (only the writer
builds bar tables).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Final

import pyarrow as pa

__all__ = ["ACTION_SCHEMA", "FORWARD_FEED", "SESSION_SCHEMA", "SIP_LAG", "LakeError", "WrongFeed"]


# The one feed of the forecasts, live and research. Never a fallback to another one.
FORWARD_FEED: Final = "sip"
# The free plan refuses SIP queries touching the last 15 minutes (Alpaca docs).
SIP_LAG: Final = timedelta(minutes=16)


class LakeError(RuntimeError):
    """The lake on disk is inconsistent with the request (e.g. feed mismatch)."""


class WrongFeed(LakeError):  # noqa: N818 - a refusal
    """A snapshot is not proven to be from ``FORWARD_FEED``."""


ACTION_SCHEMA: Final = pa.schema(
    [
        pa.field("id", pa.string(), nullable=False),
        pa.field("symbol", pa.string(), nullable=False),
        pa.field("type", pa.string(), nullable=False),
        pa.field("ex_date", pa.date32(), nullable=False),
        pa.field("process_date", pa.date32(), nullable=True),
        pa.field("old_rate", pa.float64(), nullable=True),
        pa.field("new_rate", pa.float64(), nullable=True),
        pa.field("cash_rate", pa.float64(), nullable=True),
        pa.field("special", pa.bool_(), nullable=True),
    ]
)

SESSION_SCHEMA: Final = pa.schema(
    [
        pa.field("day", pa.date32(), nullable=False),
        pa.field("open_local", pa.string(), nullable=False),  # "HH:MM" exchange time
        pa.field("close_local", pa.string(), nullable=False),
        pa.field("open_utc", pa.timestamp("us", tz="UTC"), nullable=False),
        pa.field("close_utc", pa.timestamp("us", tz="UTC"), nullable=False),
    ]
)
