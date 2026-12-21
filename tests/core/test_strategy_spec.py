"""Strategy spec schema: typed JSON only, closed vocabulary, no code."""

from __future__ import annotations

import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from tests.backtester.helpers import HYP, spec

from kestrel_core.strategy_spec import (
    EMA_WARMUP_MULTIPLE,
    Atr,
    Const,
    Ema,
    Price,
    Ret,
    RollingHigh,
    Sma,
    StrategySpec,
    lookback,
)

GOLDEN = Path(__file__).resolve().parents[1] / "fixtures" / "strategy_spec.schema.json"


def test_valid_spec_round_trips_through_json() -> None:
    s = spec(target={"r_multiple": "2"}, max_bars_held=10, exit={"all_of": [
        {"left": {"kind": "ema", "period": 5}, "op": "crosses_below",
         "right": {"kind": "sma", "period": 10}}]})  # fmt: skip
    again = StrategySpec.model_validate_json(s.canonical_json())
    assert again == s
    assert again.spec_hash() == s.spec_hash()
    assert len(s.spec_hash()) == 64


@pytest.mark.parametrize(
    "over",
    [
        {"extra_field": 1},
        {"risk_fraction": "0.06"},  # above MAX_RISK_FRACTION
        {"risk_fraction": "0"},
        {"bar_minutes": 15},
        {"universe": ["QQQ", "QQQ"]},
        {"universe": []},
        {"universe": ["qqq"]},
        {"strategy_id": "Bad Id"},
        {"direction": "both"},
        {"entry": {"all_of": []}},
        {"entry": {"all_of": [{"left": {"kind": "python", "code": "1"}, "op": "gt",
                               "right": {"kind": "const", "value": 1}}]}},
        {"entry": {"all_of": [{"left": {"kind": "const", "value": 1}, "op": "gt",
                               "right": {"kind": "const", "value": 0}}]}},
        {"entry": {"all_of": [{"left": {"kind": "sma", "period": 1}, "op": "gt",
                               "right": {"kind": "price"}}]}},
        {"entry": {"all_of": [{"left": {"kind": "sma", "period": 391}, "op": "gt",
                               "right": {"kind": "price"}}]}},
        {"entry": {"all_of": [{"left": {"kind": "price"}, "op": "eval",
                               "right": {"kind": "price"}}]}},
        {"entry": {"all_of": [{"left": {"kind": "price"}, "op": "gt",
                               "right": {"kind": "const", "value": "nan"}}]}},
        {"stop": {"kind": "percent", "pct": "0"}},
        {"stop": {"kind": "atr", "period": 14}},  # multiple missing
        {"target": {"r_multiple": "-1"}},
        {"hypothesis": {"counterparty": "short", "why_persists": HYP["why_persists"]}},
        {"hypothesis": None},
        {"spec_version": 2},
    ],
)  # fmt: skip
def test_invalid_specs_rejected(over: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        spec(**over)


def test_lookback_and_warmup() -> None:
    assert lookback(Price()) == 1
    assert lookback(Const(value=1)) == 1
    assert lookback(Sma(period=10)) == 10
    assert lookback(Ema(period=10)) == 10 * EMA_WARMUP_MULTIPLE
    assert lookback(Ret(period=5)) == 6
    assert lookback(RollingHigh(period=5)) == 6
    assert lookback(Atr(period=14)) == 15
    s = spec(stop={"kind": "atr", "period": 20, "multiple": "2"})
    assert s.warmup_bars == 21  # ATR stop dominates rolling_high(3)


def _strings(schema: dict[str, Any]) -> set[str]:
    """Names of every property that accepts a free string with no pattern or enum."""
    out: set[str] = set()
    defs = schema.get("$defs", {})
    for model in [schema, *defs.values()]:
        for name, prop in model.get("properties", {}).items():
            options = prop.get("anyOf", [prop])
            for o in options:
                if o.get("type") == "string" and not {"pattern", "enum", "const", "format"} & set(
                    o
                ):
                    out.add(name)
    return out


DECIMAL_FIELDS = {"multiple", "pct", "r_multiple", "risk_fraction"}


def test_no_free_text_reaches_the_engine() -> None:
    # Ids/symbols have patterns, kinds/ops are enums. Decimal fields accept numeric
    # strings (validated as Decimal). The only free text is the hypothesis, which
    # is stored and reported, never interpreted.
    free = _strings(StrategySpec.model_json_schema())
    assert free == {"counterparty", "why_persists"} | DECIMAL_FIELDS, free
    with pytest.raises(ValidationError):
        spec(risk_fraction="__import__('os')")


def test_json_schema_matches_golden_file() -> None:
    current = StrategySpec.model_json_schema()
    if os.environ.get("KESTREL_UPDATE_GOLDEN") == "1":
        GOLDEN.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n")
    assert json.loads(GOLDEN.read_text()) == current, (
        "StrategySpec schema changed; review, then rerun with KESTREL_UPDATE_GOLDEN=1"
    )


def test_spec_hash_changes_with_any_field() -> None:
    a = spec()
    b = spec(risk_fraction=str(Decimal("0.011")))
    assert a.spec_hash() != b.spec_hash()
