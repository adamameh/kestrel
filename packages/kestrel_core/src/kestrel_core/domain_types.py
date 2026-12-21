"""Shared primitive types.

* Ids are constrained strings (validated when used inside pydantic models).
* Money and prices are ``Decimal``; ``require_decimal`` rejects floats so binary
  rounding never leaks into risk math.
* All datetimes are timezone-aware UTC (hard rule 7). ``ensure_utc`` rejects naive
  datetimes and any non-zero offset rather than silently converting.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Final

from pydantic import AfterValidator, StringConstraints

__all__ = [
    "ID_PATTERN",
    "AgentId",
    "BucketId",
    "Direction",
    "Symbol",
    "TeamId",
    "UtcDatetime",
    "ensure_utc",
    "require_decimal",
]

ID_PATTERN: Final = r"^[a-z][a-z0-9_-]{1,63}$"
SYMBOL_PATTERN: Final = r"^[A-Z][A-Z0-9.]{0,9}$"

AgentId = Annotated[str, StringConstraints(pattern=ID_PATTERN)]
TeamId = Annotated[str, StringConstraints(pattern=ID_PATTERN)]
BucketId = Annotated[str, StringConstraints(pattern=ID_PATTERN)]
Symbol = Annotated[str, StringConstraints(pattern=SYMBOL_PATTERN)]


class Direction(StrEnum):
    LONG = "long"
    SHORT = "short"


def ensure_utc(dt: datetime) -> datetime:
    """Return ``dt`` normalised to ``UTC``; raise if naive or not offset zero."""
    if not isinstance(dt, datetime):
        raise TypeError("expected a datetime")
    offset = dt.utcoffset()
    if dt.tzinfo is None or offset is None:
        raise ValueError("naive datetime; all timestamps must be UTC")
    if offset != timedelta(0):
        raise ValueError("non-UTC datetime; convert to UTC at the boundary")
    return dt.astimezone(UTC)


UtcDatetime = Annotated[datetime, AfterValidator(ensure_utc)]


def require_decimal(name: str, value: object) -> Decimal:
    """Return ``value`` if it is a finite Decimal; floats and others are refused."""
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise TypeError(f"{name} must be Decimal, got {type(value).__name__}")
    if not value.is_finite():
        raise ValueError(f"{name} must be finite")
    return value
