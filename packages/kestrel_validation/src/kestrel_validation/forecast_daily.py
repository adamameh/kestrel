"""One daily forecast pass, after the close (Phase 5A.2). Safe to run any number of times.

1. record owner-approved exclusions, then resolve every session that is final (the next
   one has closed) and whose data is complete;
2. if today's session closed less than the lock ago, issue each registered version's
   forecast for the next session. A version that already forecast it is skipped.

A session nobody forecast in time is MISSED: counted, never backfilled. Data problems
leave that step undone and are reported; they never produce a guessed forecast. The
calendar decides everything about time; the scheduler may fire as often as it likes.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Final

from kestrel_core.market_calendar import MarketCalendar, Session
from kestrel_models.base import DailySeries, FitError
from kestrel_models.forecaster import FrozenForecaster
from kestrel_validation.forecast_intake import BatchMessage
from kestrel_validation.forecast_ledger import (
    Batch,
    ExclusionRequest,
    ForecastIntegrityError,
    ForecastLedger,
    ForecastRefused,
    Inputs,
)
from kestrel_validation.forecast_scorer import record_checkpoints, resolve_due
from kestrel_validation.submissions import Outcome

__all__ = ["DailyReport", "data_ready_at", "missed_sessions", "run_daily"]

ACTOR: Final = "forecast-job"
READY_AFTER: Final = timedelta(minutes=20)  # free SIP data lags 15 minutes
Send = Callable[[bytes], tuple[Outcome, str]]  # in process now; Pub/Sub + drain later


@dataclass
class DailyReport:
    session: date | None  # the session whose close this pass forecast from
    issued: list[str] = field(default_factory=list)
    refused: dict[str, str] = field(default_factory=dict)
    waiting: dict[str, str] = field(default_factory=dict)  # not enough forward sessions yet
    resolved: list[date] = field(default_factory=list)
    unresolved: dict[date, str] = field(default_factory=dict)
    missed: dict[str, int] = field(default_factory=dict)
    problem: str | None = None


def data_ready_at(s: Session) -> datetime:
    return s.close_utc + READY_AFTER


def missed_sessions(
    ledger: ForecastLedger, calendar: MarketCalendar, first: date, now: datetime
) -> dict[str, int]:
    """Per forecaster: sessions since registration whose lock passed with no batch,
    not counting sessions before the version had enough forward history. ``first`` is
    the first forward session; it supplies only a previous close, so no return."""
    entries = ledger.entries()
    have = {(e.body["version"], e.body["data_session"]) for e in entries if e.kind == "batch"}
    lock = timedelta(minutes=ledger.plan.lock_minutes)
    out: dict[str, int] = {}
    for e in entries:
        if e.kind != "version":
            continue
        f = FrozenForecaster.model_validate(e.body)
        n, day, out[f.forecaster_id] = -1, first, out.get(f.forecaster_id, 0)
        while day <= calendar.exchange_date(now):
            s = calendar.session_on(day)
            day += timedelta(days=1)
            if s is None:
                continue
            n += 1
            if e.timestamp > s.close_utc + lock or now <= s.close_utc + lock:
                continue
            if n >= f.min_history and (f.version, s.day.isoformat()) not in have:
                out[f.forecaster_id] += 1
    return out


def run_daily(  # noqa: PLR0913 - keyword-only wiring
    *,
    ledger: ForecastLedger,
    calendar: MarketCalendar,
    inputs: Inputs,
    send: Send,
    clock: Callable[[], datetime],
    first: date,
    exclusions: Sequence[ExclusionRequest] = (),
) -> DailyReport:
    now = clock()
    s = calendar.session_on(calendar.exchange_date(now))
    due = s is not None and data_ready_at(s) <= now
    late = s is not None and now > s.close_utc + timedelta(minutes=ledger.plan.lock_minutes)
    rep = DailyReport(session=s.day if s is not None and due and not late else None)
    have = {(x.symbol, x.session) for x in ledger.exclusions()}
    for x in exclusions:  # owner-approved data faults, before anything is scored
        if (x.symbol, x.session) not in have:
            try:
                ledger.exclude(actor=ACTOR, request=x)
            except (ForecastRefused, FitError) as exc:
                rep.refused[f"exclusion of {x.symbol} {x.session}"] = str(exc)
    rep.resolved, rep.unresolved = resolve_due(ledger, calendar, inputs, now, actor=ACTOR)
    record_checkpoints(ledger, actor=ACTOR)
    if s is not None and rep.session is not None:
        _issue(ledger, inputs, send, clock, s, rep)
    rep.missed = missed_sessions(ledger, calendar, first, clock())
    return rep


def _issue(  # noqa: PLR0913, PLR0917 - internal step of run_daily
    ledger: ForecastLedger, inputs: Inputs, send: Send, clock: Callable[[], datetime],
    s: Session, rep: DailyReport,
) -> None:  # fmt: skip
    target = ledger.next_session(s).day
    done = {b.version for b in ledger.batches() if b.target_session == target}
    cache: dict[str, DailySeries] = {}
    for f in ledger.versions().values():
        if f.version in done:
            continue
        try:
            for sym in f.fits:
                if sym not in cache:
                    cache[sym] = inputs(sym, s.day, ledger.excluded(sym))
        except (FitError, OSError, ValueError, RuntimeError) as exc:
            rep.problem = f"no forecasts, inputs unusable: {type(exc).__name__}: {exc}"[:300]
            return
        n = min(len(cache[sym]) for sym in f.fits)
        if n < f.min_history:
            rep.waiting[f.forecaster_id] = f"{n} of {f.min_history} sessions"
            continue
        try:
            _send_one(f, cache, send, clock, s, target, rep)
        except ForecastIntegrityError:
            raise  # the ledger is broken: stop everything
        except (FitError, OSError, ValueError, RuntimeError) as exc:
            # One bad model must not cost the others their session.
            rep.refused[f.forecaster_id] = f"failed: {type(exc).__name__}: {exc}"[:200]


def _send_one(  # noqa: PLR0913, PLR0917 - internal step of _issue
    f: FrozenForecaster, cache: dict[str, DailySeries], send: Send,
    clock: Callable[[], datetime], s: Session, target: date, rep: DailyReport,
) -> None:  # fmt: skip
    batch = Batch(
        forecaster_id=f.forecaster_id, version=f.version, data_session=s.day,
        target_session=target, issued_at=clock(), data_cutoff=s.close_utc,
        inputs_hash={k: cache[k].data_hash() for k in f.fits},
        values={k: f.forecast(cache[k]) for k in f.fits},
    )  # fmt: skip
    outcome, why = send(BatchMessage(actor=ACTOR, body=batch).model_dump_json().encode())
    if outcome is Outcome.REFUSED:
        rep.refused[f.forecaster_id] = why
    else:
        rep.issued.append(f.forecaster_id)
