from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from kestrel_core.clock import FakeClock, SystemClock
from kestrel_core.domain_types import ensure_utc, require_decimal


def test_ensure_utc_rejects_naive() -> None:
    with pytest.raises(ValueError, match="naive"):
        ensure_utc(datetime(2026, 1, 2, 3, 4))  # noqa: DTZ001


def test_ensure_utc_rejects_non_utc_offset() -> None:
    with pytest.raises(ValueError, match="non-UTC"):
        ensure_utc(datetime(2026, 1, 2, tzinfo=ZoneInfo("America/New_York")))


def test_ensure_utc_accepts_zero_offset_zones() -> None:
    dt = datetime(2026, 1, 2, tzinfo=timezone(timedelta(0)))
    assert ensure_utc(dt).tzinfo is UTC


def test_require_decimal_rejects_float_and_nan() -> None:
    with pytest.raises(TypeError):
        require_decimal("x", 1.5)
    with pytest.raises(TypeError):
        require_decimal("x", True)
    with pytest.raises(ValueError, match="finite"):
        require_decimal("x", Decimal("NaN"))
    assert require_decimal("x", Decimal("1.5")) == Decimal("1.5")


def test_system_clock_is_utc() -> None:
    assert SystemClock().now().utcoffset() == timedelta(0)


def test_fake_clock_moves_forward_only() -> None:
    c = FakeClock(datetime(2026, 1, 1, tzinfo=UTC))
    c.advance(timedelta(minutes=5))
    assert c.now() == datetime(2026, 1, 1, 0, 5, tzinfo=UTC)
    with pytest.raises(ValueError, match="backwards"):
        c.advance(timedelta(seconds=-1))
