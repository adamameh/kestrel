"""1m bars to daily return and realized variance."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from kestrel_core.adjust import ActionKind, CorporateAction
from kestrel_core.bars import Bar
from kestrel_core.market_calendar import Session
from kestrel_models.base import FitError
from kestrel_models.daily import daily_series


def _session(day: int, minutes: int = 390) -> Session:
    o = datetime(2020, 1, day, 14, 30, tzinfo=UTC)
    return Session(date(2020, 1, day), o, o + timedelta(minutes=minutes))


def _bars(s: Session, open_: str, close: str) -> list[Bar]:
    """Flat at ``open_`` until the last minute, which closes at ``close``."""
    n = int((s.close_utc - s.open_utc) / timedelta(minutes=1))
    out = []
    for i in range(n):
        o = Decimal(open_)
        c = Decimal(close) if i == n - 1 else o
        out.append(Bar(symbol="QQQ", ts=s.open_utc + timedelta(minutes=i), minutes=1, open=o,
                       high=max(o, c), low=min(o, c), close=c, volume=10, trade_count=1,
                       vwap=None))  # fmt: skip
    return out


A, B = _session(2), _session(3, 210)  # the second is an early close


def test_return_and_variance_cover_close_to_close() -> None:
    d = daily_series("QQQ", _bars(A, "100", "100") + _bars(B, "102", "101"), [], [A, B])
    assert d.days == (B.day,)
    assert d.ret[0] == pytest.approx(100 * math.log(1.01))
    overnight, last = 100 * math.log(1.02), 100 * math.log(101 / 102)
    assert d.rv[0] == pytest.approx(overnight**2 + last**2)


@pytest.mark.parametrize(
    ("action", "open_"),
    [
        (CorporateAction("QQQ", B.day, ActionKind.SPLIT, ratio=Decimal(2)), "50"),
        (CorporateAction("QQQ", B.day, ActionKind.DIVIDEND, cash=Decimal(1)), "99"),
    ],
)
def test_splits_and_dividends_are_not_moves(action: CorporateAction, open_: str) -> None:
    bars = _bars(A, "100", "100") + _bars(B, open_, str(Decimal(open_) * Decimal("1.01")))
    d = daily_series("QQQ", bars, [action], [A, B])
    assert d.ret[0] == pytest.approx(100 * math.log(1.01))


def test_holes_and_out_of_session_bars_are_refused() -> None:
    a, b = _bars(A, "100", "100"), _bars(B, "100", "101")
    with pytest.raises(FitError, match="minutes present"):
        daily_series("QQQ", a + b[:100], [], [A, B])
    with pytest.raises(FitError, match="not a listed session"):
        daily_series("QQQ", a + b, [], [A])
    late = _bars(_session(3), "100", "101")  # full-day bars on an early close
    with pytest.raises(FitError, match="outside the regular session"):
        daily_series("QQQ", a + late, [], [A, B])
