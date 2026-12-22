"""Forward-lane inputs as daily series: the one builder both sides use, so governance
can rebuild a forecaster's inputs and compare hashes (owner: enforced, not trusted)."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from pathlib import Path

from kestrel_core.market_calendar import EXCHANGE_TZ, Session, SessionSpec
from kestrel_lake.forward import load_forward_actions, load_forward_bars, read_forward_sessions
from kestrel_models.base import DailySeries, FitError
from kestrel_models.daily import daily_series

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

    def history(self, symbol: str, through: date) -> DailySeries:
        sessions = [to_session(s) for s in read_forward_sessions(self._root) if s.day <= through]
        if not sessions or sessions[-1].day != through:
            raise FitError(f"no stored session on {through}")
        bars = load_forward_bars(symbol, sessions[0].day, through, self._root)
        actions = [a for a in load_forward_actions([symbol], self._root) if a.ex_date <= through]
        return daily_series(symbol, bars, actions, sessions)
