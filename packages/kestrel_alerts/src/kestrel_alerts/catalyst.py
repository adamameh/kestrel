"""Optional catalyst flags: earnings within 48 hours (deterministic, no LLM).

The check is best-effort context. It never blocks or delays an alert beyond its
timeout: any timeout, provider error, missing provider or daily call cap returns
``CatalystFlags(status=UNAVAILABLE, reason=...)`` and the alert fires anyway.

Only a fixture provider exists; a real earnings source is an owner decision (none
chosen yet). Headline keyword flags are deliberately not built (owner, 2026-12-21).
"""

from __future__ import annotations

import concurrent.futures
import threading
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from typing import Final, Protocol

from kestrel_alerts.schema import CatalystFlags, CatalystStatus
from kestrel_core.clock import Clock
from kestrel_core.domain_types import ensure_utc
from kestrel_core.market_calendar import MarketCalendar

__all__ = [
    "EARNINGS_WINDOW",
    "CatalystChecker",
    "DailyCallBudget",
    "EarningsProvider",
    "FixtureEarningsProvider",
]

EARNINGS_WINDOW: Final = timedelta(hours=48)


class EarningsProvider(Protocol):
    def next_earnings(self, symbol: str, after: datetime) -> datetime | None:
        """Next scheduled earnings time (UTC) at or after ``after``, or None."""
        ...


class FixtureEarningsProvider:
    def __init__(self, events: Mapping[str, Sequence[datetime]]) -> None:
        self._events = {s: sorted(ensure_utc(t) for t in ts) for s, ts in events.items()}

    def next_earnings(self, symbol: str, after: datetime) -> datetime | None:
        return next((t for t in self._events.get(symbol, ()) if t >= after), None)


class DailyCallBudget:
    """Hard cap on provider calls per exchange date. Enforced in code, not config text."""

    def __init__(self, max_calls: int, clock: Clock) -> None:
        if max_calls < 0:
            raise ValueError("max_calls must be >= 0")
        self._max = max_calls
        self._clock = clock
        self._day: date | None = None
        self._used = 0
        self._lock = threading.Lock()

    def try_take(self) -> bool:
        today = MarketCalendar.exchange_date(self._clock.now())
        with self._lock:
            if today != self._day:
                self._day, self._used = today, 0
            if self._used >= self._max:
                return False
            self._used += 1
            return True


def _unavailable(reason: str) -> CatalystFlags:
    return CatalystFlags(status=CatalystStatus.UNAVAILABLE, reason=reason)


class CatalystChecker:
    def __init__(
        self,
        provider: EarningsProvider | None,
        budget: DailyCallBudget,
        *,
        timeout_s: float = 1.0,
    ) -> None:
        if timeout_s <= 0:
            raise ValueError("timeout_s must be > 0")
        self._provider = provider
        self._budget = budget
        self._timeout = timeout_s
        # Two workers: one hung call cannot stall every later check past its timeout.
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="catalyst"
        )

    def close(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

    def check(self, symbol: str, now: datetime) -> CatalystFlags:
        """Never raises. Returns UNAVAILABLE with a short reason on any problem."""
        try:
            now = ensure_utc(now)
            if self._provider is None:
                return _unavailable("no_provider")
            if not self._budget.try_take():
                return _unavailable("budget_cap")
            fut = self._pool.submit(self._provider.next_earnings, symbol, now)
            try:
                t = fut.result(timeout=self._timeout)
            except concurrent.futures.TimeoutError:
                fut.cancel()
                return _unavailable("timeout")
            if t is None:
                return CatalystFlags(status=CatalystStatus.OK, earnings_within_48h=False)
            t = ensure_utc(t)
            within = now <= t <= now + EARNINGS_WINDOW
            return CatalystFlags(
                status=CatalystStatus.OK,
                earnings_within_48h=within,
                earnings_at=t if within else None,
            )
        except Exception as exc:  # noqa: BLE001 - optional context must never break alerts
            return _unavailable(f"error:{type(exc).__name__}"[:64])
