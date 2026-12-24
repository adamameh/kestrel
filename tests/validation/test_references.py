"""F56: P04 references on daily bars. References, not candidates."""

from __future__ import annotations

import itertools
import math
import random
from datetime import date, time, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from tests.backtester.helpers import bar, et
from tests.validation.test_guards import VALIDATION

from kestrel_core.adjust import ActionKind, CorporateAction
from kestrel_core.bars import Bar
from kestrel_core.market_calendar import Session, SessionSpec
from kestrel_lake.holdout import load_policy
from kestrel_models.base import FitError
from kestrel_models.daily import daily_series
from kestrel_validation import band_touch
from kestrel_validation import references as ref
from kestrel_validation.daily_prices import DayPrice, daily_prices
from kestrel_validation.references import SLOW, crossover_positions, references

D0 = date(2020, 1, 1)


def _prices(closes: list[float], gap: float = 0.0) -> list[DayPrice]:
    """Row i goes from closes[i] to closes[i+1]; ``gap`` = share of the move made overnight."""
    out = []
    for i, (a, b) in enumerate(itertools.pairwise(closes)):
        o = a + (b - a) * gap
        out.append(DayPrice(D0 + timedelta(i), a, o, max(a, b, o), min(a, b, o), b))
    return out


def _walk(n: int, seed: int = 1, drift: float = 0.0) -> list[float]:
    rng, out = random.Random(seed), [100.0]
    for _ in range(n):
        out.append(out[-1] * math.exp(drift + rng.gauss(0, 0.01)))
    return out


def test_buy_and_hold_is_the_price_change_from_the_first_open() -> None:
    closes = _walk(400)
    ps = _prices(closes, gap=0.5)
    hold, cross = references("X", ps)
    assert (hold.first_day, hold.sessions) == (cross.first_day, cross.sessions)
    assert hold.first_day == ps[SLOW].day  # warm after 200 closes, traded at the next open
    assert hold.total_return == pytest.approx(closes[-1] / ps[SLOW].open - 1)
    assert (hold.trades, hold.days_held) == (1, hold.sessions)


def test_the_crossover_trades_at_the_next_open_and_never_sees_the_day_it_trades() -> None:
    # Flat, then one jump, made half overnight. The close of the jump day turns the signal.
    closes = [100.0] * (SLOW + 20) + [120.0, 132.0, 132.0]
    ps = _prices(closes, gap=0.5)
    _, cross = references("X", ps)
    # Day of the jump: not held. Next day: bought at its open (126), not at 120.
    assert cross.total_return == pytest.approx(132 / 126 - 1)
    assert (cross.trades, cross.days_held) == (1, 2)


def test_a_later_price_never_changes_an_earlier_position() -> None:
    ps = _prices(_walk(320, seed=4))
    full = crossover_positions(ps)
    assert full[: SLOW - 1] == [None] * (SLOW - 1)
    assert None not in full[SLOW - 1 :]
    assert {True, False} <= set(full)
    for cut in range(SLOW, len(ps), 17):
        assert crossover_positions(ps[:cut]) == full[:cut]


def test_the_crossover_leaves_a_falling_market() -> None:
    closes = [100 * 1.002**k for k in range(301)]
    top = closes[-1]
    closes += [top * 0.99**k for k in range(1, 300)]
    hold, cross = references("X", _prices(closes))
    assert cross.max_drawdown < hold.max_drawdown
    assert cross.total_return > hold.total_return
    assert cross.trades == 2


def test_windows() -> None:
    ps = _prices(_walk(300))
    start, end = ps[250].day, ps[280].day
    for r in references("X", ps, start, end):
        assert (r.first_day, r.last_day, r.sessions) == (start, end, 31)
    with pytest.raises(FitError, match="not warm"):
        references("X", ps, ps[100].day)  # never a silently shorter window
    with pytest.raises(FitError, match="fewer than 2"):
        references("X", ps[:SLOW])


def test_the_command_refuses_the_holdout_before_reading_anything(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def never(*_a: object) -> None:
        raise AssertionError("read data")

    monkeypatch.setattr(ref, "refuse_sealed_rows", never)
    monkeypatch.setattr(ref, "load_prices", never)
    sealed = load_policy().holdout_start
    assert ref.main(["--end", str(sealed)]) == 2
    assert "REFUSED" in capsys.readouterr().out


def test_both_reports_ask_the_sealed_reader_for_nothing_after_the_last_open_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P04 and P06 share this loader, so they end on the same day."""
    asked: list[date] = []

    def bars(_root: Path, _symbol: str, _start: date, end: date) -> list[Bar]:
        asked.append(end)
        raise LookupError

    first = SessionSpec(day=date(2016, 1, 4), open=time(9, 30), close=time(16))
    monkeypatch.setattr(ref, "read_sessions", lambda _root: [first])
    monkeypatch.setattr(ref, "load_bars", bars)
    assert vars(band_touch)["load_prices"] is ref.load_prices
    with pytest.raises(LookupError):
        ref.load_prices("QQQ")
    assert asked == [date(2025, 6, 17)] == [load_policy().holdout_start - timedelta(days=1)]


def _bars(days: list[date], px: float = 100.0) -> tuple[list[Bar], list[Session]]:
    rng, bars, sessions = random.Random(2), list[Bar](), []
    for d in days:
        t = et(d, 9, 30)
        sessions.append(Session(d, t, t + timedelta(minutes=390)))
        for i in range(390):
            nxt = px * math.exp(rng.gauss(0, 0.0005))
            o, c = Decimal(f"{px:.2f}"), Decimal(f"{nxt:.2f}")
            bars.append(bar(t + timedelta(minutes=i), o, max(o, c) + 1, min(o, c) - 1, c))
            px = nxt
    return bars, sessions


def test_daily_prices_agree_with_the_forecasters_series() -> None:
    days = [date(2024, 1, d) for d in (2, 3, 4, 5)]
    bars, sessions = _bars(days)
    acts = [CorporateAction("QQQ", days[2], ActionKind.DIVIDEND, cash=Decimal(2)),
            CorporateAction("QQQ", days[3], ActionKind.SPLIT, ratio=Decimal(2))]  # fmt: skip
    ps = daily_prices("QQQ", bars, acts, sessions)
    want = daily_series("QQQ", bars, acts, sessions)
    assert tuple(p.day for p in ps) == want.days
    assert [p.ret for p in ps] == pytest.approx(list(want.ret), abs=1e-9)
    raw = [[b for b in bars if b.day == d] for d in days[1:]]
    assert [p.high for p in ps] == [float(max(b.high for b in r)) for r in raw]
    assert [p.low for p in ps] == [float(min(b.low for b in r)) for r in raw]
    assert [p.open for p in ps] == [float(r[0].open) for r in raw]
    with pytest.raises(FitError, match="minutes present"):
        daily_prices("QQQ", bars[:800], acts, sessions)
    with pytest.raises(FitError, match="not a listed session"):
        daily_prices("QQQ", bars, acts, sessions[1:])


def test_nothing_that_judges_reads_a_reference_or_the_band_report() -> None:
    for p in VALIDATION.glob("*.py"):
        if p.name not in {"references.py", "band_touch.py", "daily_prices.py"}:
            text = p.read_text()
            assert "validation.references" not in text, p.name
            assert "band_touch" not in text, p.name
