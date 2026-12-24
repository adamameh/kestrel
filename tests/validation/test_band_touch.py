"""F56: P06, the band hit rate on days that touched the band."""

from __future__ import annotations

import math
import random
from datetime import date, timedelta

import pytest

from kestrel_models.base import DailySeries
from kestrel_validation.band_touch import BandTouch, band_touch, describe, pooled
from kestrel_validation.daily_prices import DayPrice
from kestrel_validation.forecast_scorer import outcome_of

D0 = date(2020, 1, 1)


def _day(i: int, ret: float, up: float, down: float) -> DayPrice:
    """Returns in percent from a base of 100: close, high and low."""

    def px(r: float) -> float:
        return 100 * math.exp(r / 100)

    return DayPrice(D0 + timedelta(i), 100.0, 100.0, px(up), px(down), px(ret))


def _quiet(n: int = 20) -> list[DayPrice]:
    """|return| = 1 on every day, so the 20-day volatility is exactly 1."""
    return [_day(i, 1.0 if i % 2 else -1.0, 1.0, -1.0) for i in range(n)]


def test_only_touch_days_count_and_a_close_back_inside_is_a_hit() -> None:
    # Same warm-up before each case: the band is 1.00 and 1.65 percent.
    cases = {
        (0.2, 0.5, -0.5): [(1, 1, 0, 0), (1, 1, 0, 0)],  # quiet
        (0.2, 1.2, -0.5): [(1, 1, 1, 1), (1, 1, 0, 0)],  # touched above, came back
        (-0.2, 0.5, -1.7): [(1, 1, 1, 1), (1, 1, 1, 1)],  # touched below, came back
        (1.4, 1.5, -0.1): [(1, 0, 1, 0), (1, 1, 0, 0)],  # closed outside the inner band
        (-2.0, 0.1, -2.1): [(1, 0, 1, 0), (1, 0, 1, 0)],  # closed outside both
    }
    for (ret, up, down), want in cases.items():
        got = band_touch("X", [*_quiet(), _day(20, ret, up, down)])
        assert [(b.days, b.inside, b.touched, b.inside_after_touch) for b in got] == want, ret


def test_the_overall_rate_hides_what_the_touch_day_rate_shows() -> None:
    b = BandTouch("X", "inside_1", days=100, inside=80, touched=30, inside_after_touch=10)
    assert b.inside_rate == 0.8
    assert b.touch_day_rate == pytest.approx(1 / 3)
    none = BandTouch("X", "inside_1", 0, 0, 0, 0)
    assert (none.inside_rate, none.touch_day_rate) == (None, None)


def test_the_band_is_the_scored_one_and_uses_only_earlier_sessions() -> None:
    rng = random.Random(5)
    ps = []
    for i in range(90):
        r = rng.gauss(0, 1)
        ps.append(_day(i, r, max(r, 0) + rng.random(), min(r, 0) - rng.random()))
    ret = tuple(p.ret for p in ps)
    s = DailySeries("X", tuple(p.day for p in ps), ret, (1.0,) * len(ret))
    out = [outcome_of(s.slice(0, i + 1)) for i in range(20, len(s))]
    one, wide = band_touch("X", ps)
    assert one.days == wide.days == 70  # nothing before 20 sessions exist
    assert one.inside == sum(bool(o.inside_1) for o in out)
    assert wide.inside == sum(bool(o.inside_165) for o in out)
    for b in (one, wide):
        # A close outside the band must have touched it.
        assert b.touched - b.inside_after_touch == b.days - b.inside
        assert b.inside_after_touch > 0
    # The printed window is the counted sessions: the 20 warm-up days are not in it.
    for row in (one, wide, *pooled([one, wide])):
        assert (row.first_day, row.last_day) == (ps[20].day, ps[-1].day)
        assert f" {ps[20].day}..{ps[-1].day} days 70," in describe(row)
    # Two halves add up to the pooled row.
    both = pooled([one, wide, one, wide])
    assert [(b.band, b.days, b.touched) for b in both] == [
        ("inside_1", 140, 2 * one.touched), ("inside_165", 140, 2 * wide.touched)]  # fmt: skip


def test_too_short_a_history_is_not_available_not_zero() -> None:
    assert [(b.days, b.inside_rate) for b in band_touch("X", _quiet(20))] == [(0, None)] * 2
    assert " n/a days 0, closed inside n/a;" in describe(band_touch("X", _quiet(20))[0])
