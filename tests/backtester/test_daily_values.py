"""The backtester feeds daily model values point in time, and stamps how."""

from __future__ import annotations

import random
from dataclasses import replace
from datetime import date, timedelta

from tests.backtester.helpers import calendar, run, session_from_closes, spec

from kestrel_core.bars import Bar

DAYS = [d for d in (date(2024, 1, 2) + timedelta(i) for i in range(45)) if d.weekday() < 5]
LOWER = {"kind": "expected_range_lower", "multiple": 0.5}
RANGE = {"entry": {"all_of": [{"left": {"kind": "price"}, "op": "lt", "right": LOWER}]}}
CAL = calendar(DAYS)


def _bars(seed: int = 1) -> list[Bar]:
    r, p, out = random.Random(seed), 100.0, []
    for d in DAYS:
        closes = []
        for _ in range(30):
            p *= 1 + r.gauss(0, 0.002)
            closes.append(round(p, 2))
        out += session_from_closes(d, closes)
    return out


def test_no_trade_before_the_range_exists_then_trades() -> None:
    res = run(spec(**RANGE), {"QQQ": _bars()}, cal=CAL)
    assert res.trades
    assert min(t.entry_ts for t in res.trades).date() >= DAYS[21]


def test_later_days_never_change_earlier_trades() -> None:
    bars = _bars()
    cut = DAYS[28]
    crash = [b if b.day < cut else replace(b, open=b.open / 2, high=b.high / 2, low=b.low / 2,
                                           close=b.close / 2, vwap=None) for b in bars]  # fmt: skip
    a = run(spec(**RANGE), {"QQQ": bars}, cal=CAL)
    b = run(spec(**RANGE), {"QQQ": crash}, cal=CAL)
    early = [t for t in a.trades if t.entry_ts.date() < cut]
    assert early
    assert early == [t for t in b.trades if t.entry_ts.date() < cut]


def test_config_hash_changes_only_for_specs_that_use_them() -> None:
    plain = run(spec(), {"QQQ": _bars()}, cal=CAL)
    ranged = run(spec(**RANGE), {"QQQ": _bars()}, cal=CAL)
    assert plain.stamp.config_hash != ranged.stamp.config_hash
