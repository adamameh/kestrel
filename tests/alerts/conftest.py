"""Fixtures for kestrel_alerts tests. No network, no cloud: fixture signals only."""

from __future__ import annotations

from decimal import Decimal

import pytest
from tests.alerts.helpers import T_OPEN, calendar_2026

from kestrel_alerts.builder import AccountView, SizingPolicy
from kestrel_core.audit import InMemoryAuditLog
from kestrel_core.clock import FakeClock
from kestrel_core.kill_switch import InMemoryKillSwitchStore, KillSwitches
from kestrel_core.market_calendar import MarketCalendar
from kestrel_core.risk import RiskBook, RiskBucketConfig


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(T_OPEN)


@pytest.fixture
def audit(clock: FakeClock) -> InMemoryAuditLog:
    return InMemoryAuditLog(clock)


@pytest.fixture
def ks_store() -> InMemoryKillSwitchStore:
    return InMemoryKillSwitchStore({"global": False, "trading": False})


@pytest.fixture
def kill_switches(ks_store: InMemoryKillSwitchStore, audit: InMemoryAuditLog) -> KillSwitches:
    return KillSwitches(ks_store, audit)


@pytest.fixture
def risk_book() -> RiskBook:
    return RiskBook(
        RiskBucketConfig(
            symbol_buckets={"QQQ": "us_equity", "XLE": "energy", "TLT": "rates"},
            bucket_cap_fractions={
                "us_equity": Decimal("0.02"),
                "energy": Decimal("0.02"),
                "rates": Decimal("0.02"),
            },
            portfolio_cap_fraction=Decimal("0.04"),
        )
    )


@pytest.fixture
def calendar() -> MarketCalendar:
    return calendar_2026()


@pytest.fixture
def account() -> AccountView:
    return AccountView(equity=Decimal("100000"), buying_power=Decimal("200000"))


@pytest.fixture
def policy() -> SizingPolicy:
    return SizingPolicy(risk_fraction=Decimal("0.005"), max_notional=Decimal("50000"))
