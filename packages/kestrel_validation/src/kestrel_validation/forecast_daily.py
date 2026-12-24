"""The daily forecast steps, after the close (Phase 5A.2). Each is safe to repeat.

* ``settle``  (governance) records owner-approved exclusions, then resolves every session
  that is final (the next one has closed) and whose data is complete;
* ``issue``   (forecaster) makes each registered version's forecast for the next session,
  if today's session closed less than the lock ago. It needs no ledger: ``IssueState``
  tells it which versions exist, which are done and which sessions are excluded;
* ``record_missed``  (governance) writes down each session whose lock passed without a
  forecast. A missed session is counted, never backfilled.

On Cloud Run each step runs under its own account. ``run_daily`` is the local rehearsal:
settle and issue in one process. Data problems leave a step undone and are reported; they
never produce a guessed forecast. The calendar decides everything about time; the
scheduler may fire as often as it likes.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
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
    Missed,
    MissedReason,
    session_after,
)
from kestrel_validation.forecast_limits import LIMITS
from kestrel_validation.forecast_scorer import record_checkpoints, resolve_due
from kestrel_validation.submissions import Outcome

__all__ = [
    "DailyReport",
    "IssueState",
    "data_ready_at",
    "issue",
    "issue_state",
    "missed_sessions",
    "open_session",
    "record_missed",
    "run_daily",
    "settle",
    "void_closed_days",
]

ACTOR: Final = "forecast-job"
READY_AFTER: Final = timedelta(minutes=20)  # free SIP data lags 15 minutes
Send = Callable[[bytes], tuple[Outcome, str]]  # in process, or a Pub/Sub publish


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


@dataclass(frozen=True)
class IssueState:
    """What a forecaster must know from the ledger, which it cannot read itself."""

    versions: Sequence[FrozenForecaster]
    done: frozenset[str]  # versions that already forecast the next session
    excluded: Mapping[str, frozenset[date]]


def data_ready_at(s: Session) -> datetime:
    return s.close_utc + READY_AFTER


def open_session(calendar: MarketCalendar, now: datetime, lock_minutes: int) -> Session | None:
    """Today's session if its data is due and its lock has not passed, else None."""
    s = calendar.session_on(calendar.exchange_date(now))
    if s is None or not data_ready_at(s) <= now <= s.close_utc + timedelta(minutes=lock_minutes):
        return None
    return s


# ------------------------------------------------------------------ governance
def _missing(
    ledger: ForecastLedger, calendar: MarketCalendar, first: date, now: datetime
) -> dict[date, list[FrozenForecaster]]:
    """Per session whose lock has passed: the versions that owed a forecast and have none.
    A version owes nothing before its registration or its first ``min_history`` forward
    sessions. ``first`` is the first forward session; it supplies only a previous close,
    so no return."""
    entries = ledger.entries()
    have = {(e.body["version"], e.body["data_session"]) for e in entries if e.kind == "batch"}
    known = [(e.timestamp, FrozenForecaster.model_validate(e.body))
             for e in entries if e.kind == "version"]  # fmt: skip
    closed = ledger.voided()
    void = ledger.void()  # returns an exclusion removed: they do not count as history
    lock = timedelta(minutes=ledger.plan.lock_minutes)
    out: dict[date, list[FrozenForecaster]] = {}
    n, day = -1, first
    while known and day <= calendar.exchange_date(now):
        s = calendar.session_on(day)
        day += timedelta(days=1)
        if s is None or s.day in closed:
            continue
        n += 1
        end = s.close_utc + lock
        if now <= end:
            continue
        lost = {sym: sum(x == sym and first < d <= s.day for x, d in void)
                for sym in {x for x, _ in void}}  # fmt: skip
        gone = [f for t, f in known if t <= end
                and n - max(lost.get(sym, 0) for sym in f.fits) >= f.min_history
                and (f.version, s.day.isoformat()) not in have]  # fmt: skip
        if gone:
            out[s.day] = gone
    return out


def missed_sessions(
    ledger: ForecastLedger, calendar: MarketCalendar, first: date, now: datetime
) -> dict[str, int]:
    """Per forecaster: sessions since registration whose lock passed with no batch."""
    out = {f.forecaster_id: 0 for f in ledger.versions().values()}
    for fs in _missing(ledger, calendar, first, now).values():
        for f in fs:
            out[f.forecaster_id] += 1
    return out


def record_missed(  # noqa: PLR0913 - keyword-only wiring
    ledger: ForecastLedger,
    calendar: MarketCalendar,
    first: date,
    now: datetime,
    *,
    reason: Callable[[date], MissedReason],
    actor: str = ACTOR,
) -> list[Missed]:
    """Write every missed session not yet in the ledger, oldest first. A day newer than
    the calendar waits: the exchange may not have opened, and an entry is permanent."""
    on = ledger.calendar_on
    known = {m.data_session for m in ledger.missed()}
    out = []
    for day, fs in sorted(_missing(ledger, calendar, first, now).items()):
        if day not in known and (on is None or day <= on):
            m = Missed(data_session=day, reason=reason(day), versions=tuple(f.version for f in fs))
            try:
                ledger.record_missed(actor=actor, missed=m)
            except ForecastRefused:
                if day not in {x.data_session for x in ledger.missed()}:
                    raise
                continue  # an overlapping run recorded it first
            out.append(m)
    return out


def void_closed_days(ledger: ForecastLedger, calendar: MarketCalendar) -> list[date]:
    """Void every past target day on which, by a calendar fetched on or after it, the
    exchange never opened."""
    on = ledger.calendar_on
    if on is None:
        return []
    open_ = {b.target_session for b in ledger.batches()} - ledger.voided()
    out = []
    for day in sorted(d for d in open_ - set(ledger.resolutions()) if d <= on):
        if calendar.session_on(day) is None:
            try:
                ledger.record_void(actor=ACTOR, session=day)
            except ForecastRefused:
                if day not in ledger.voided():
                    raise
                continue  # an overlapping run voided it first
            out.append(day)
    return out


def settle(  # noqa: PLR0913 - keyword-only wiring
    rep: DailyReport,
    *,
    ledger: ForecastLedger,
    calendar: MarketCalendar,
    inputs: Inputs,
    now: datetime,
    exclusions: Sequence[ExclusionRequest] = (),
) -> None:
    have = {(x.symbol, x.session) for x in ledger.exclusions()}
    for x in exclusions:  # owner-approved data faults, before anything is scored
        if (x.symbol, x.session) not in have:
            try:
                ledger.exclude(actor=ACTOR, request=x)
            except (ForecastRefused, FitError) as exc:
                rep.refused[f"exclusion of {x.symbol} {x.session}"] = str(exc)
    rep.resolved, rep.unresolved = resolve_due(ledger, calendar, inputs, now, actor=ACTOR)
    record_checkpoints(ledger, actor=ACTOR)


def issue_state(ledger: ForecastLedger, s: Session) -> IssueState:
    target = ledger.next_session(s).day
    versions = tuple(ledger.versions().values())
    return IssueState(
        versions=versions,
        done=frozenset(b.version for b in ledger.batches() if b.target_session == target),
        excluded={sym: ledger.excluded(sym) for f in versions for sym in f.fits},
    )


# ------------------------------------------------------------------ forecaster
def issue(  # noqa: PLR0913 - keyword-only wiring
    rep: DailyReport,
    *,
    state: IssueState,
    calendar: MarketCalendar,
    session: Session,
    inputs: Inputs,
    send: Send,
    clock: Callable[[], datetime],
    settings_hash: str | None = None,
) -> None:
    target = session_after(calendar, session).day
    cache: dict[str, DailySeries] = {}
    for f in state.versions:
        if f.version in state.done:
            continue
        try:
            for sym in f.fits:
                if sym not in cache:
                    cache[sym] = inputs(sym, session.day, state.excluded.get(sym, frozenset()))
                    wrong = LIMITS.problem(cache[sym])
                    if wrong is not None:
                        raise FitError(wrong)
        except (FitError, OSError, ValueError, RuntimeError) as exc:
            rep.problem = f"no forecasts, inputs unusable: {type(exc).__name__}: {exc}"[:300]
            return
        n = min(len(cache[sym]) for sym in f.fits)
        if n < f.min_history:
            rep.waiting[f.forecaster_id] = f"{n} of {f.min_history} sessions"
            continue
        try:
            _send_one(f, cache, send, clock, session, target, rep, settings_hash)
        except ForecastIntegrityError:
            raise  # the ledger is broken: stop everything
        except (FitError, OSError, ValueError, RuntimeError) as exc:
            # One bad model must not cost the others their session.
            rep.refused[f.forecaster_id] = f"failed: {type(exc).__name__}: {exc}"[:200]


def _send_one(  # noqa: PLR0913, PLR0917 - internal step of issue
    f: FrozenForecaster, cache: dict[str, DailySeries], send: Send,
    clock: Callable[[], datetime], s: Session, target: date, rep: DailyReport,
    settings_hash: str | None,
) -> None:  # fmt: skip
    values = {k: f.forecast(cache[k]) for k in f.fits}
    for k, v in values.items():
        wrong = LIMITS.forecast_problem(k, v)
        if wrong is not None:
            raise FitError(wrong)
    batch = Batch(
        forecaster_id=f.forecaster_id, version=f.version, data_session=s.day,
        target_session=target, issued_at=clock(), data_cutoff=s.close_utc,
        inputs_hash={k: cache[k].data_hash() for k in f.fits},
        values=values, settings_hash=settings_hash,
    )  # fmt: skip
    outcome, why = send(BatchMessage(actor=ACTOR, body=batch).model_dump_json().encode())
    if outcome is Outcome.REFUSED:
        rep.refused[f.forecaster_id] = why
    else:
        rep.issued.append(f.forecaster_id)


# ------------------------------------------------------------------ local rehearsal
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
    s = open_session(calendar, now, ledger.plan.lock_minutes)
    rep = DailyReport(session=None if s is None else s.day)
    settle(rep, ledger=ledger, calendar=calendar, inputs=inputs, now=now, exclusions=exclusions)
    if s is not None:
        issue(rep, state=issue_state(ledger, s), calendar=calendar, session=s, inputs=inputs,
              send=send, clock=clock)  # fmt: skip
    rep.missed = missed_sessions(ledger, calendar, first, clock())
    return rep
