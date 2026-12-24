"""The frozen forecasters give the same numbers for the same inputs, for good.

``frozen_outputs.json`` was written by the code at 02d207d, before branch audit-fixes changed
any. Inputs are made up. If a test here fails, a forecaster changed: stop and ask the
owner. Never rewrite the file to make it pass.
"""

from __future__ import annotations

import json
import math
import random
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from kestrel_core.adjust import ActionKind, CorporateAction
from kestrel_core.bars import Bar
from kestrel_core.market_calendar import Session
from kestrel_models.base import DailySeries
from kestrel_models.daily import daily_series
from kestrel_validation.forecast_freeze import load_forecasters

REPO = Path(__file__).resolve().parents[2]
GOLDEN = Path(__file__).resolve().parents[1] / "fixtures" / "frozen_outputs.json"
LENGTHS = (1, 20, 22, 23, 60, 300)
FROZEN = {f.forecaster_id: f for f in load_forecasters(REPO / "config")}


def made_up(symbol: str, n: int) -> DailySeries:
    r = random.Random(f"frozen-{symbol}")
    days = [date(2030, 1, 1) + timedelta(days=i) for i in range(300)]
    ret = [r.gauss(0.03, 1.1) for _ in days]
    rv = [math.exp(r.gauss(0.0, 0.7)) for _ in days]
    return DailySeries(symbol, tuple(days[-n:]), tuple(ret[-n:]), tuple(rv[-n:]))


def made_up_bars() -> tuple[list[Bar], list[Session]]:
    """Three short sessions of one-minute bars; the last closes early."""
    r, price = random.Random("frozen-bars"), Decimal(100)
    bars: list[Bar] = []
    sessions = []
    for i, minutes in enumerate((390, 390, 210)):
        start = datetime(2030, 1, 7 + i, 14, 30, tzinfo=UTC)
        sessions.append(Session(start.date(), start, start + timedelta(minutes=minutes)))
        for m in range(minutes):
            new = (price * Decimal(str(round(1 + r.gauss(0, 0.0006), 6)))).quantize(Decimal("0.01"))
            bars.append(Bar(symbol="QQQ", ts=start + timedelta(minutes=m), minutes=1, open=price,
                            high=max(price, new), low=min(price, new), close=new, volume=10,
                            trade_count=1, vwap=None))  # fmt: skip
            price = new
    return bars, sessions


def current() -> dict[str, Any]:
    out: dict[str, Any] = {"versions": {k: f.version for k, f in FROZEN.items()}, "forecasts": {}}
    for k, f in FROZEN.items():
        for sym in f.fits:
            for n in (n for n in LENGTHS if n >= f.min_history):
                out["forecasts"][f"{k}/{sym}/{n}"] = f.forecast(made_up(sym, n))
    bars, sessions = made_up_bars()
    paid = CorporateAction("QQQ", sessions[1].day, ActionKind.DIVIDEND, cash=Decimal("0.4"))
    s = daily_series("QQQ", bars, [paid], sessions)
    out["inputs"] = {"days": [str(d) for d in s.days], "ret": list(s.ret), "rv": list(s.rv)}
    return out


GOT = current()
WANT: dict[str, Any] = json.loads(GOLDEN.read_text())


def test_no_version_hash_changed() -> None:
    assert GOT["versions"] == WANT["versions"]


def test_the_same_cases_are_covered() -> None:
    assert GOT["forecasts"].keys() == WANT["forecasts"].keys()
    assert {k.split("/")[0] for k in WANT["forecasts"]} == set(FROZEN)


@pytest.mark.parametrize("case", sorted(GOT["forecasts"]))
def test_identical_input_gives_the_identical_forecast(case: str) -> None:
    # 1e-12: the last digit of exp and log differs between a Mac and Linux.
    assert GOT["forecasts"][case] == pytest.approx(WANT["forecasts"][case], rel=1e-12, abs=0)


def test_identical_bars_give_the_identical_inputs() -> None:
    assert GOT["inputs"]["days"] == WANT["inputs"]["days"]
    for k in ("ret", "rv"):
        assert GOT["inputs"][k] == pytest.approx(WANT["inputs"][k], rel=1e-12, abs=0)
