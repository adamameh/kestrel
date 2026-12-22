"""garch_vol and expected_range in the spec, the engine and the backtester."""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from tests.backtester.helpers import et
from tests.models.sims import simulate

from kestrel_core.adjust import ActionKind, CorporateAction
from kestrel_core.bars import Bar
from kestrel_core.market_calendar import Session
from kestrel_core.signals import DailyValues, SessionInfo, SignalAction, SignalEngine
from kestrel_core.strategy_spec import StrategySpec
from kestrel_executor.signal_path import build_signal_engine
from kestrel_models import MODELS
from kestrel_models.base import FitError
from kestrel_models.indicators import daily_values, values_from
from kestrel_validation.perturb import perturbations
from kestrel_validation.splits import warmup_sessions

TEXT = "a plausible reason, long enough for the schema"


def _spec(left: dict[str, Any], op: str, right: dict[str, Any]) -> StrategySpec:
    return StrategySpec.model_validate({
        "strategy_id": "range-1", "family_id": "h-001", "universe": ["QQQ"], "bar_minutes": 1,
        "hypothesis": {"counterparty": TEXT, "why_persists": TEXT}, "direction": "long",
        "entry": {"all_of": [{"left": left, "op": op, "right": right}]},
        "stop": {"kind": "percent", "pct": "1"}, "risk_fraction": "0.005",
    })  # fmt: skip


BELOW = _spec({"kind": "price"}, "lt", {"kind": "expected_range_lower", "multiple": 1.0})
QUIET = _spec({"kind": "garch_vol"}, "lt", {"kind": "const", "value": 0.01})


def test_values_use_only_earlier_sessions() -> None:
    s = simulate(5, "garch", 560)
    base = values_from(s)
    k = 540
    wild = replace(s, ret=s.ret[:k] + tuple(20.0 for _ in s.ret[k:]))
    got = values_from(wild)
    assert got[: k + 1] == base[: k + 1]
    assert got[k + 1] != base[k + 1]
    assert base[19] == (None, None)
    assert base[20][0] is not None
    assert base[499][1] is None
    f = MODELS["garch11"].fit(s.slice(0, 500))  # fitted on exactly the first 500
    assert base[500][1] == pytest.approx(
        math.sqrt(MODELS["garch11"].forecast(f, s.slice(0, 500))) / 100
    )


def _day(d: date, price: str) -> tuple[Session, list[Bar]]:
    o = et(d, 9, 30)
    p = Decimal(price)
    bars = [Bar("QQQ", o + timedelta(minutes=i), 1, p, p, p, p, 10, 1, None) for i in range(30)]
    return Session(d, o, o + timedelta(minutes=30)), bars


def test_previous_close_is_restated_for_a_split() -> None:
    days = [_day(date(2024, 3, 4), "100"), _day(date(2024, 3, 5), "50")]
    split = CorporateAction("QQQ", date(2024, 3, 5), ActionKind.SPLIT, ratio=Decimal(2))
    # A flat series has zero variance, which the series type refuses: move the open.
    days[1][1][0] = replace(days[1][1][0], open=Decimal("50.5"), high=Decimal("50.5"))
    v = daily_values("QQQ", [b for _, bs in days for b in bs], [split], [s for s, _ in days])
    assert v[date(2024, 3, 4)] == DailyValues()
    assert v[date(2024, 3, 5)].prev_close == 50.0


def _decide(spec: StrategySpec, values: DailyValues | None, price: str) -> SignalAction:
    s, bars = _day(date(2024, 3, 5), price)
    daily = {} if values is None else {s.day: values}
    eng = SignalEngine(spec, "QQQ", daily=daily)
    eng.start_session(
        SessionInfo(s.day, s.open_utc, s.close_utc, s.close_utc - timedelta(minutes=5))
    )
    return eng.on_bar(bars[0], None).action


def test_engine_reads_the_range_and_garch_vol() -> None:
    v = DailyValues(prev_close=100.0, range_vol=0.02, garch_vol=0.005)  # lower band = 98
    assert _decide(BELOW, v, "97.99") is SignalAction.ENTER
    assert _decide(BELOW, v, "98.01") is SignalAction.HOLD
    assert _decide(QUIET, v, "100") is SignalAction.ENTER
    assert _decide(QUIET, replace(v, garch_vol=0.02), "100") is SignalAction.HOLD


def test_undefined_values_never_enter_and_a_missing_source_is_refused() -> None:
    assert _decide(BELOW, DailyValues(), "1") is SignalAction.HOLD
    assert _decide(BELOW, None, "1") is SignalAction.HOLD  # no values for this session
    with pytest.raises(ValueError, match="none were supplied"):
        SignalEngine(BELOW, "QQQ")
    with pytest.raises(ValueError, match="none were supplied"):
        build_signal_engine(BELOW, "QQQ")  # the executor has no source yet (Phase 8)


def test_embargo_and_perturbation_cover_the_new_indicators() -> None:
    assert warmup_sessions(BELOW) == 21
    assert warmup_sessions(QUIET) == 63
    swept = {p.param for p in perturbations(BELOW)}
    assert "entry.all_of[0].right.multiple" in swept


def test_timestamps_are_utc() -> None:
    s, _ = _day(date(2024, 3, 5), "1")
    assert s.open_utc == datetime(2024, 3, 5, 14, 30, tzinfo=UTC)


def test_a_missing_session_is_never_bridged() -> None:
    days = [_day(date(2024, 3, d), p) for d, p in ((4, "100"), (5, "101"), (6, "102"))]
    bars = days[0][1] + days[2][1]
    with pytest.raises(FitError, match="0 of 30"):
        daily_values("QQQ", bars, [], [s for s, _ in days])
