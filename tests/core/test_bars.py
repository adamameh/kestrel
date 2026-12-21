"""Bar validation and the single 5m resampler."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from tests.backtester.helpers import DAY1, DAY2, bar, et, flat_session

from kestrel_core.bars import Bar, BarError, resample

D = Decimal
S1 = (et(DAY1, 9, 30), et(DAY1, 10, 0))
S2 = (et(DAY2, 9, 30), et(DAY2, 10, 0))


def test_bar_validation() -> None:
    t = et(DAY1, 9, 30)
    with pytest.raises(BarError):
        Bar("QQQ", t, 1, D(1), D("0.5"), D("0.4"), D(1), 1, 1)  # high < open
    with pytest.raises(BarError):
        Bar("QQQ", t, 2, D(1), D(1), D(1), D(1), 1, 1)  # unsupported size
    with pytest.raises(BarError):
        Bar("QQQ", t, 1, D(0), D(1), D(0), D(1), 1, 1)
    with pytest.raises(BarError):
        Bar("QQQ", t, 1, 1.0, D(1), D(1), D(1), 1, 1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="naive"):
        Bar("QQQ", datetime(2024, 3, 4, 14, 30), 1, D(1), D(1), D(1), D(1), 1, 1)  # noqa: DTZ001
    with pytest.raises(BarError, match="vwap"):
        Bar("QQQ", t, 1, D(1), D(1), D(1), D(1), 1, 1, vwap=D(0))
    b = bar(t, 100)
    assert b.end == t + timedelta(minutes=1)
    assert b.day == DAY1


def test_resample_5m_ohlcv() -> None:
    t = et(DAY1, 9, 30)
    one = [
        bar(t, 10, 12, 9, 11, volume=100, trades=5),
        bar(t + timedelta(minutes=1), 11, 15, 10, 14, volume=300, trades=7),
        # minute 2 missing
        bar(t + timedelta(minutes=4), 14, 14, 8, 9, volume=0, trades=0),
        bar(t + timedelta(minutes=5), 9, 9, 9, 9, volume=50, trades=1),
    ]
    out = resample(one, 5, [S1])
    assert len(out) == 2
    a, b = out
    assert (a.ts, a.minutes, a.end) == (t, 5, t + timedelta(minutes=5))
    assert (a.open, a.high, a.low, a.close) == (D(10), D(15), D(8), D(9))
    assert (a.volume, a.trade_count, a.source_bars) == (400, 12, 3)
    assert a.vwap == (one[0].vwap * 100 + one[1].vwap * 300) / 400  # type: ignore[operator]
    assert (b.ts, b.source_bars, b.close) == (t + timedelta(minutes=5), 1, D(9))


def test_resample_never_merges_across_sessions() -> None:
    bars = flat_session(DAY1) + flat_session(DAY2)
    out = resample(bars, 5, [S1, S2])
    assert len(out) == 12
    assert {b.day for b in out[:6]} == {DAY1}
    assert all(b.source_bars == 5 for b in out)


def test_resample_1m_is_identity_and_rejects_bad_input() -> None:
    bars = flat_session(DAY1)
    assert resample(bars, 1, [S1]) == bars
    with pytest.raises(BarError, match="outside every session"):
        resample([bar(et(DAY1, 10, 5), 1)], 5, [S1])
    with pytest.raises(BarError, match="grid"):
        resample(bars, 5, [(et(DAY1, 9, 31), et(DAY1, 10, 0))])
    with pytest.raises(BarError, match="increasing"):
        resample([bars[1], bars[0]], 5, [S1])
    with pytest.raises(BarError, match="1m"):
        resample([bar(et(DAY1, 9, 30), 1, minutes=5)], 5, [S1])
    with pytest.raises(BarError):
        resample(bars, 3, [S1])


def test_bucket_alignment_uses_utc_epoch() -> None:
    t = datetime(2024, 3, 4, 14, 33, tzinfo=UTC)  # 09:33 ET
    [b] = resample([bar(t, 1)], 5, [S1])
    assert b.ts == datetime(2024, 3, 4, 14, 30, tzinfo=UTC)
