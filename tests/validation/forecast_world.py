"""A forward lane with fake inputs, a real calendar object and a movable clock."""

from __future__ import annotations

import math
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

import numpy as np

from kestrel_core.audit import InMemoryAuditLog
from kestrel_core.clock import FakeClock
from kestrel_core.market_calendar import MarketCalendar, SessionSpec, StaticCalendarSource
from kestrel_models import DailySeries, FitError
from kestrel_models.forecaster import FrozenForecaster, Target, freeze
from kestrel_validation.chain_store import CheckpointAnchor, MemoryObjects
from kestrel_validation.forecast_ledger import (
    Batch,
    ForecastLedger,
    forecast_store,
    load_alpha_plan,
)

SYMS = ("AAA", "BBB")
START = date(2027, 1, 4)
EARLY = date(2027, 1, 29)  # early close, 13:00
CUT = dict.fromkeys(SYMS, 1.5)
DAYS = [d for d in (START + timedelta(i) for i in range(60)) if d.weekday() < 5]


def series(symbol: str, days: list[date], seed: int = 0) -> DailySeries:
    r = np.random.default_rng([seed, *symbol.encode()])
    n = len(days)
    return DailySeries(symbol, tuple(days), tuple(r.standard_normal(n).tolist()),
                       tuple((r.chisquare(20, n) / 20).tolist()))  # fmt: skip


def past(symbol: str, n: int = 600, last: date = date(2025, 6, 17)) -> DailySeries:
    return series(symbol, [last - timedelta(n - 1 - i) for i in range(n)], 7)


def forecaster(fid: str, model: str, *targets: Target) -> FrozenForecaster:
    return freeze(fid, model, targets, [past(s) for s in SYMS], CUT)


def calendar() -> MarketCalendar:
    specs = [SessionSpec(d, time(9, 30), time(13, 0) if d == EARLY else time(16, 0)) for d in DAYS]
    return MarketCalendar(StaticCalendarSource(DAYS[0], DAYS[-1], specs), fetch_days=10)


@dataclass
class World:
    objects: MemoryObjects = field(default_factory=MemoryObjects)
    clock: FakeClock = field(default_factory=lambda: FakeClock(datetime(2027, 1, 4, tzinfo=UTC)))
    cal: MarketCalendar = field(default_factory=calendar)
    broken: set[date] = field(default_factory=set)  # sessions whose data is missing
    approved: Callable[[str], bool] = lambda _v: True
    closed: set[date] = field(default_factory=set)  # the exchange never opened (known later)
    calendar_on: date | None = None
    settings_hash: str | None = None  # governance's own
    require_settings: bool = False

    def __post_init__(self) -> None:
        self.audit = InMemoryAuditLog(self.clock)
        self.ledger = self.open()

    def is_approved(self, version: str) -> bool:
        return self.approved(version)  # looked up now, so a test can change it

    def open(self) -> ForecastLedger:
        return ForecastLedger(
            forecast_store(self.objects), anchor=CheckpointAnchor(self.objects, "head.json"),
            clock=self.clock, audit=self.audit, calendar=self.cal, inputs=self.inputs,
            fault=lambda _s, d: "0 of 390 minutes present" if d in self.broken else None,
            plan=load_alpha_plan(), vol_cut=CUT,
            approved=self.is_approved, calendar_on=self.calendar_on,
            settings_hash=self.settings_hash, require_settings=self.require_settings,
        )  # fmt: skip

    def learn(self, on: date, *closed: date) -> None:
        """Reopen the ledger with the calendar as fetched on ``on``."""
        self.closed, self.calendar_on = set(closed), on
        specs = [SessionSpec(d, time(9, 30), time(16, 0)) for d in DAYS if d not in self.closed]
        self.cal = MarketCalendar(StaticCalendarSource(DAYS[0], DAYS[-1], specs), fetch_days=10)
        self.ledger = self.open()

    def inputs(self, symbol: str, day: date, excluded: Collection[date] = ()) -> DailySeries:
        days = [d for d in DAYS if d <= day and d not in self.closed]
        if (set(days) - set(excluded)) & self.broken:
            raise OSError("no data")
        lost = set(excluded) | {DAYS[DAYS.index(d) + 1] for d in excluded}
        if day in lost:
            raise FitError("excluded")
        x = series(symbol, days)
        keep = [i for i, d in enumerate(days) if d not in lost]
        return DailySeries(symbol, *(tuple(v[i] for i in keep) for v in (x.days, x.ret, x.rv)))  # type: ignore[arg-type]

    def close(self, day: date) -> datetime:
        s = self.cal.session_on(day)
        assert s is not None
        return s.close_utc

    def at(self, day: date, minutes: float) -> None:
        self.clock.set(self.close(day) + timedelta(minutes=minutes))

    def batch(self, f: FrozenForecaster, day: date) -> Batch:
        hist = {s: self.inputs(s, day) for s in SYMS}
        return Batch(
            forecaster_id=f.forecaster_id, version=f.version, data_session=day,
            target_session=DAYS[DAYS.index(day) + 1], issued_at=self.clock.now(),
            data_cutoff=self.close(day),
            inputs_hash={s: h.data_hash() for s, h in hist.items()},
            values={s: f.forecast(h) for s, h in hist.items()},
        )  # fmt: skip


def finite(x: float | None) -> bool:
    return x is not None and math.isfinite(x)
