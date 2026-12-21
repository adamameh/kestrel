"""Risk buckets: correlated symbols share one cap; portfolio cap; unmapped symbols."""

from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from kestrel_core.risk import RiskBook, RiskBucketConfig, RiskDecision

D = Decimal
EQUITY = D(100_000)


def config() -> RiskBucketConfig:
    return RiskBucketConfig(
        symbol_buckets={"SPY": "us-index", "QQQ": "us-index", "IWM": "us-index", "GLD": "gold"},
        bucket_cap_fractions={"us-index": D("0.02"), "gold": D("0.01")},
        portfolio_cap_fraction=D("0.025"),
    )


@pytest.fixture
def book() -> RiskBook:
    return RiskBook(config())


def test_first_position_within_bucket_cap_approved(book: RiskBook) -> None:
    r = book.check(equity=EQUITY, symbol="SPY", qty=500, risk_per_share=D(2))  # $1000
    assert r.decision is RiskDecision.APPROVE
    assert r.qty == 500


def test_correlated_second_position_is_shrunk_to_shared_cap(book: RiskBook) -> None:
    book.set_open_risk("SPY", D(1500))  # bucket cap is $2000
    r = book.check(equity=EQUITY, symbol="QQQ", qty=400, risk_per_share=D(2))  # wants $800
    assert r.decision is RiskDecision.SHRINK
    assert r.qty == 250  # $500 room / $2
    assert r.reason == "bucket cap"


def test_correlated_position_rejected_when_bucket_full(book: RiskBook) -> None:
    book.set_open_risk("SPY", D(1200))
    book.set_open_risk("IWM", D(800))
    r = book.check(equity=EQUITY, symbol="QQQ", qty=1, risk_per_share=D("0.01"))
    assert r.decision is RiskDecision.REJECT
    assert r.qty == 0


def test_uncorrelated_bucket_unaffected_by_full_bucket(book: RiskBook) -> None:
    book.set_open_risk("SPY", D(2000))
    r = book.check(equity=EQUITY, symbol="GLD", qty=100, risk_per_share=D(5))  # $500
    assert r.decision is RiskDecision.APPROVE


def test_portfolio_cap_binds_across_buckets(book: RiskBook) -> None:
    book.set_open_risk("SPY", D(2000))
    # gold bucket has $1000 room but the portfolio only has $500 left.
    r = book.check(equity=EQUITY, symbol="GLD", qty=200, risk_per_share=D(5))
    assert r.decision is RiskDecision.SHRINK
    assert r.qty == 100
    assert r.reason == "portfolio cap"


def test_unmapped_symbol_rejected(book: RiskBook) -> None:
    r = book.check(equity=EQUITY, symbol="TSLA", qty=1, risk_per_share=D(1))
    assert r.decision is RiskDecision.REJECT
    assert r.reason == "unmapped symbol"
    with pytest.raises(ValueError, match="no risk bucket"):
        book.set_open_risk("TSLA", D(10))


def test_closing_a_position_frees_capacity(book: RiskBook) -> None:
    book.set_open_risk("SPY", D(2000))
    assert book.check(equity=EQUITY, symbol="QQQ", qty=1, risk_per_share=D(1)).qty == 0
    book.close("SPY")
    assert book.check(equity=EQUITY, symbol="QQQ", qty=1, risk_per_share=D(1)).qty == 1


def test_lower_equity_shrinks_caps(book: RiskBook) -> None:
    book.set_open_risk("SPY", D(1000))
    r = book.check(equity=D(50_000), symbol="QQQ", qty=10, risk_per_share=D(1))
    assert r.decision is RiskDecision.REJECT  # cap now $1000, already used


def test_invalid_inputs_rejected(book: RiskBook) -> None:
    for kw in (
        {"equity": D(0), "qty": 1, "risk_per_share": D(1)},
        {"equity": EQUITY, "qty": 0, "risk_per_share": D(1)},
        {"equity": EQUITY, "qty": 1, "risk_per_share": D(0)},
    ):
        r = book.check(symbol="SPY", **kw)  # type: ignore[arg-type]
        assert r.decision is RiskDecision.REJECT


@pytest.mark.parametrize(
    "kwargs",
    [
        {"portfolio_cap_fraction": D(0)},
        {"bucket_cap_fractions": {"us-index": D("0.03"), "gold": D("0.01")}},  # > portfolio
        {"bucket_cap_fractions": {"us-index": D("0.02")}},  # gold has no cap
    ],
)
def test_config_validation(kwargs: dict[str, object]) -> None:
    base = config().model_dump()
    base.update(kwargs)
    with pytest.raises(ValidationError):
        RiskBucketConfig.model_validate(base)


@given(
    existing=st.lists(
        st.tuples(
            st.sampled_from(["SPY", "QQQ", "IWM", "GLD"]),
            st.decimals(min_value=D(0), max_value=D(3000), places=2),
        ),
        max_size=4,
    ),
    symbol=st.sampled_from(["SPY", "QQQ", "IWM", "GLD"]),
    qty=st.integers(min_value=1, max_value=100_000),
    rps=st.decimals(min_value=D("0.01"), max_value=D(100), places=2),
)
def test_property_approved_risk_never_breaches_caps(
    existing: list[tuple[str, Decimal]], symbol: str, qty: int, rps: Decimal
) -> None:
    book = RiskBook(config())
    for s, amt in existing:
        book.set_open_risk(s, amt)
    r = book.check(equity=EQUITY, symbol=symbol, qty=qty, risk_per_share=rps)
    assert 0 <= r.qty <= qty
    if r.qty == 0:
        return
    bucket = book.bucket_of(symbol)
    assert bucket is not None
    cfg = config()
    added = rps * r.qty
    assert book.bucket_open_risk(bucket) + added <= EQUITY * cfg.bucket_cap_fractions[bucket]
    assert book.total_open_risk() + added <= EQUITY * cfg.portfolio_cap_fraction
