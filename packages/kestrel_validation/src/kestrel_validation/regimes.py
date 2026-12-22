"""Regime slices (Phase 4C): the candidate's per-session returns, reported per
calendar year and per named stress period, inside non-holdout data only.

The named periods live in ``config/governance/regimes.json`` (owner-set). The
loader refuses a period that reaches the sealed holdout, and ``regime_slices``
refuses any session on or after the holdout start. A period the data covers only
partly is reported as ``partial`` with its real first and last session; one the
data does not reach has no metrics (None, shown as "n/a"). Coverage is judged
against the calendar's first and last SESSIONS inside a window, not its calendar
dates (review finding: Jan 1 is never a session, so complete years read as
partial). If the calendar does not cover the whole window, it is not "full".

Slices are cut from the ONE full-range run (the same series DSR uses), not rerun
per window. That is valid for the intraday 4A strategies (DECISIONS.md, Phase 4B):
only equity crosses a session, and the per-session return normalizes it.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, model_validator

from kestrel_core.errors import CalendarDataError
from kestrel_core.market_calendar import MarketCalendar
from kestrel_lake.holdout import HoldoutSealedError, readable_until
from kestrel_validation.stats import compounded_return, max_drawdown, sharpe

__all__ = [
    "REGIMES_PATH",
    "RegimeConfig",
    "RegimePeriod",
    "RegimeSlice",
    "load_regimes",
    "regime_slices",
]

REGIMES_PATH: Path = Path(__file__).resolve().parents[4] / "config" / "governance" / "regimes.json"
_FROZEN: Final = ConfigDict(frozen=True, extra="forbid")


class RegimePeriod(BaseModel):
    model_config = _FROZEN

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,63}$")
    start: date
    end: date  # inclusive

    @model_validator(mode="after")
    def _order(self) -> RegimePeriod:
        if self.end < self.start:
            raise ValueError(f"period {self.name} ends before it starts")
        return self


class RegimeConfig(BaseModel):
    model_config = _FROZEN

    periods: tuple[RegimePeriod, ...] = Field(min_length=1)
    approved_by: str = Field(min_length=1)
    set_on: date
    note: str = ""

    @model_validator(mode="after")
    def _unique(self) -> RegimeConfig:
        names = [p.name for p in self.periods]
        if len(set(names)) != len(names):
            raise ValueError("duplicate period names")
        return self


def _cutoff() -> date:
    c = readable_until()
    assert c is not None  # noqa: S101 - no grant passed, so always a date
    return c


def load_regimes(path: Path | None = None) -> RegimeConfig:
    path = path or REGIMES_PATH
    try:
        cfg = RegimeConfig.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError) as exc:
        raise ValueError(f"regime config unreadable at {path.name}: {exc}") from exc
    cutoff = _cutoff()
    for p in cfg.periods:
        if p.end >= cutoff:
            raise HoldoutSealedError(
                f"regime {p.name} ends {p.end.isoformat()}, on or after the holdout start "
                f"{cutoff.isoformat()}"
            )
    return cfg


class RegimeSlice(BaseModel):
    model_config = _FROZEN

    name: str
    kind: Literal["year", "period"]
    start: date  # requested bounds
    end: date
    coverage: Literal["full", "partial", "none"]
    first_session: date | None
    last_session: date | None
    n_sessions: int
    n_trades: int  # trades exiting inside the slice
    sharpe: float | None  # per session; None: < 2 sessions or no variance
    total_return: float | None
    max_drawdown: float | None

    def as_json(self) -> dict[str, JsonValue]:
        return self.model_dump(mode="json")


def _session_bounds(calendar: MarketCalendar, start: date, end: date) -> tuple[date, date] | None:
    """First and last open session in [start, end]; None if the calendar does not
    cover every day of it (or it has no session)."""
    first = last = None
    d = start
    while d <= end:
        try:
            if calendar.session_on(d) is not None:
                first = first or d
                last = d
        except CalendarDataError:
            return None
        d += timedelta(days=1)
    return None if first is None or last is None else (first, last)


def _slice(  # noqa: PLR0913 - keyword-only builder
    *, name: str, kind: Literal["year", "period"], start: date, end: date,
    sessions: Sequence[date], returns: Sequence[float], trade_exit_days: Sequence[date],
    calendar: MarketCalendar,
) -> RegimeSlice:  # fmt: skip
    idx = [i for i, d in enumerate(sessions) if start <= d <= end]
    rs = [returns[i] for i in idx]
    first = sessions[idx[0]] if idx else None
    last = sessions[idx[-1]] if idx else None
    bounds = _session_bounds(calendar, start, end) if idx else None
    if not idx:
        coverage: Literal["full", "partial", "none"] = "none"
    elif bounds is not None and sessions[0] <= bounds[0] and sessions[-1] >= bounds[1]:
        coverage = "full"
    else:
        coverage = "partial"
    return RegimeSlice(
        name=name, kind=kind, start=start, end=end, coverage=coverage,
        first_session=first, last_session=last, n_sessions=len(rs),
        n_trades=sum(start <= d <= end for d in trade_exit_days),
        sharpe=sharpe(rs) if len(rs) >= 2 else None,
        total_return=compounded_return(rs) if rs else None,
        max_drawdown=max_drawdown(rs) if rs else None,
    )  # fmt: skip


def regime_slices(
    sessions: Sequence[date],
    returns: Sequence[float],
    trade_exit_days: Sequence[date],
    config: RegimeConfig,
    *,
    calendar: MarketCalendar,
) -> tuple[RegimeSlice, ...]:
    """One slice per calendar year in the data, then one per named period."""
    if len(sessions) != len(returns):
        raise ValueError("sessions and returns differ in length")
    if not sessions:
        raise ValueError("no sessions")
    if list(sessions) != sorted(set(sessions)):
        raise ValueError("sessions must be strictly increasing")
    cutoff = _cutoff()
    if sessions[-1] >= cutoff or any(d >= cutoff for d in trade_exit_days):
        raise HoldoutSealedError(f"regime slices may not use sessions on or after {cutoff}")

    def one(name: str, kind: Literal["year", "period"], start: date, end: date) -> RegimeSlice:
        return _slice(name=name, kind=kind, start=start, end=end, sessions=sessions,
                      returns=returns, trade_exit_days=trade_exit_days,
                      calendar=calendar)  # fmt: skip

    years = range(sessions[0].year, sessions[-1].year + 1)
    out = [one(str(y), "year", date(y, 1, 1), date(y, 12, 31)) for y in years]
    out += [one(p.name, "period", p.start, p.end) for p in config.periods]
    return tuple(out)
