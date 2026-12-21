"""Sizing math: worked examples, rounding down, caps, invalid inputs, properties."""

from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from kestrel_core.domain_types import Direction
from kestrel_core.errors import SizingError
from kestrel_core.sizing import (
    MAX_RISK_FRACTION,
    BindingCap,
    SizingConstraints,
    size_position,
)

D = Decimal


def test_worked_example_long() -> None:
    # $100k equity, 1% risk = $1000; entry 50, stop 48 -> $2/share -> 500 shares.
    r = size_position(
        equity=D(100_000),
        risk_fraction=D("0.01"),
        entry=D(50),
        stop=D(48),
        direction=Direction.LONG,
    )
    assert r.qty == 500
    assert r.risk_amount == D(1000)
    assert r.notional == D(25_000)
    assert r.binding is BindingCap.RISK


def test_worked_example_short() -> None:
    r = size_position(
        equity=D(100_000),
        risk_fraction=D("0.005"),
        entry=D(40),
        stop=D("41.50"),
        direction=Direction.SHORT,
    )
    assert r.qty == 333  # 500 / 1.5 = 333.33 -> 333
    assert r.risk_amount == D("499.50")


def test_always_rounds_down() -> None:
    r = size_position(
        equity=D(10_000),
        risk_fraction=D("0.01"),
        entry=D("10.00"),
        stop=D("9.03"),
        direction=Direction.LONG,
    )
    assert r.qty == 103  # 100 / 0.97 = 103.09
    assert r.risk_amount <= r.risk_budget


def test_tiny_equity_gives_zero() -> None:
    r = size_position(
        equity=D(100),
        risk_fraction=D("0.01"),
        entry=D(500),
        stop=D(490),
        direction=Direction.LONG,
    )
    assert r.qty == 0
    assert r.risk_amount == 0


def test_max_notional_binds() -> None:
    r = size_position(
        equity=D(100_000),
        risk_fraction=D("0.01"),
        entry=D(50),
        stop=D("49.90"),
        direction=Direction.LONG,
        constraints=SizingConstraints(max_notional=D(20_000)),
    )
    assert r.qty == 400
    assert r.binding is BindingCap.MAX_NOTIONAL


def test_buying_power_binds() -> None:
    r = size_position(
        equity=D(100_000),
        risk_fraction=D("0.01"),
        entry=D(50),
        stop=D(48),
        direction=Direction.LONG,
        constraints=SizingConstraints(max_notional=D(50_000), buying_power=D("4999.99")),
    )
    assert r.qty == 99
    assert r.binding is BindingCap.BUYING_POWER


@pytest.mark.parametrize(
    ("entry", "stop", "direction"),
    [
        (D(50), D(50), Direction.LONG),  # stop == entry
        (D(50), D(51), Direction.LONG),  # long stop above entry
        (D(50), D(49), Direction.SHORT),  # short stop below entry
        (D(0), D(-1), Direction.LONG),
        (D(50), D(0), Direction.LONG),
    ],
)
def test_bad_stops_rejected(entry: Decimal, stop: Decimal, direction: Direction) -> None:
    with pytest.raises(SizingError):
        size_position(
            equity=D(100_000),
            risk_fraction=D("0.01"),
            entry=entry,
            stop=stop,
            direction=direction,
        )


@pytest.mark.parametrize("fraction", [D(0), D("-0.01"), MAX_RISK_FRACTION + D("0.0001"), D(1)])
def test_risk_fraction_bounds(fraction: Decimal) -> None:
    with pytest.raises(SizingError):
        size_position(
            equity=D(100_000),
            risk_fraction=fraction,
            entry=D(50),
            stop=D(48),
            direction=Direction.LONG,
        )


def test_non_positive_equity_rejected() -> None:
    with pytest.raises(SizingError):
        size_position(
            equity=D(0),
            risk_fraction=D("0.01"),
            entry=D(50),
            stop=D(48),
            direction=Direction.LONG,
        )


def test_float_inputs_rejected() -> None:
    with pytest.raises(TypeError):
        size_position(
            equity=100_000.0,  # type: ignore[arg-type]
            risk_fraction=D("0.01"),
            entry=D(50),
            stop=D(48),
            direction=Direction.LONG,
        )


def test_negative_constraint_rejected() -> None:
    with pytest.raises(SizingError):
        SizingConstraints(buying_power=D(-1))


prices = st.decimals(min_value=D("0.01"), max_value=D(5000), places=2)


@given(
    equity=st.decimals(min_value=D(1), max_value=D(10_000_000), places=2),
    fraction=st.decimals(min_value=D("0.0001"), max_value=MAX_RISK_FRACTION, places=4),
    entry=prices,
    stop=prices,
    notional=st.none() | st.decimals(min_value=D(0), max_value=D(1_000_000), places=2),
)
def test_property_never_exceeds_budget_or_caps(
    equity: Decimal, fraction: Decimal, entry: Decimal, stop: Decimal, notional: Decimal | None
) -> None:
    if entry == stop:
        return
    direction = Direction.LONG if stop < entry else Direction.SHORT
    r = size_position(
        equity=equity,
        risk_fraction=fraction,
        entry=entry,
        stop=stop,
        direction=direction,
        constraints=SizingConstraints(max_notional=notional),
    )
    assert r.qty >= 0
    assert r.risk_amount <= equity * fraction
    # One more share would break the binding limit (we did round down, not too far).
    if r.binding is BindingCap.RISK:
        assert (r.qty + 1) * r.risk_per_share > equity * fraction
    if notional is not None:
        assert r.notional <= notional
