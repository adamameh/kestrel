"""Forward-lane inputs as daily series: the one builder both sides use, so governance
can rebuild a forecaster's inputs and compare hashes (owner: enforced, not trusted)."""

from __future__ import annotations

import itertools
from collections.abc import Collection
from datetime import UTC, date, datetime, time
from pathlib import Path

from kestrel_core.bars import Bar, BarError
from kestrel_core.market_calendar import EXCHANGE_TZ, Session, SessionSpec
from kestrel_lake.forward import load_forward_actions, load_forward_bars, read_forward_sessions
from kestrel_models.base import DailySeries, FitError
from kestrel_models.daily import daily_series, session_fault

__all__ = ["ForwardInputs", "to_session"]


def to_session(s: SessionSpec) -> Session:
    def utc(t: time) -> datetime:
        return datetime.combine(s.day, t, tzinfo=EXCHANGE_TZ).astimezone(UTC)

    return Session(day=s.day, open_utc=utc(s.open), close_utc=utc(s.close))


class ForwardInputs:
    """``history(symbol, day)``: every forward session up to and including ``day``,
    regular-hours bars only, last bar at or before the close (``daily_series``
    refuses anything outside the session)."""

    def __init__(self, root: Path | None = None) -> None:
        self._root = root

    def history(self, symbol: str, through: date, excluded: Collection[date] = ()) -> DailySeries:
        sessions = [to_session(s) for s in read_forward_sessions(self._root) if s.day <= through]
        if not sessions or sessions[-1].day != through:
            raise FitError(f"no stored session on {through}")
        # Excluded sessions are owner-approved data faults (forecast_ledger). The session
        # after one has no return either, so nothing can be forecast or resolved from it.
        if {s.day for s in sessions[-2:]} & set(excluded):
            raise FitError(f"{symbol} {through}: no return, a session it needs is excluded")
        bars: list[Bar] = []
        for _, run in itertools.groupby(sessions, key=lambda s: s.day in excluded):
            part = list(run)
            if part[0].day not in excluded:
                bars += load_forward_bars(symbol, part[0].day, part[-1].day, self._root)
        actions = [a for a in load_forward_actions([symbol], self._root) if a.ex_date <= through]
        return daily_series(symbol, bars, actions, sessions, excluded)

    def fault(self, symbol: str, day: date) -> str | None:
        """Why this session's stored bars are unusable by the fixed rule, or None."""
        found = [to_session(s) for s in read_forward_sessions(self._root) if s.day == day]
        if not found:
            raise FitError(f"no stored session on {day}")
        try:
            bars = load_forward_bars(symbol, day, day, self._root)
        except BarError as exc:
            return f"corrupt bar: {exc}"[:200]
        return session_fault(bars, found[0])
