"""The official daily passes, cloud-free (Phase 5A.2b). The entry point is
``scripts/forecast_cloud.py``; each pass runs under its own service account.

* ``govern_pass``  (kst-governance) the only writer of the ledger. Inside the window it
  settles, publishes what the forecaster must know, and drains the queue; after the lock
  it records missed sessions and writes the scoreboard.
* ``forecast_pass``  (kst-forecaster) reads the snapshot and governance's state file and
  publishes forecasts. It cannot read or write the ledger.

Kill switches, read at the start and again for every queued message. ``forecasting``
halted: nothing is issued or accepted, scoring goes on. ``global`` halted: nothing
happens except refusing queued forecasts, recording missed sessions and alerting.
Missing or unreadable counts as halted.

Everything written to the forward bucket is create-only:
``state/{day}/ready.json``, ``state/{day}/done-{version}.json``,
``state/{day}/halted.json``, ``state/{day}/closed.json``, ``scoreboard/{day}.json``,
``state/{day}/alerted-{kind}.json`` (an alert that must not repeat every ten minutes).
Both passes may run any number of times; idle ones leave before opening the ledger.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict

from kestrel_core.kill_switch import FORECASTING_SCOPE, KillSwitches
from kestrel_core.market_calendar import MarketCalendar, Session
from kestrel_lake.snapshot import (
    SnapshotManifest,
    SnapshotObjects,
    fetch_snapshot,
    latest_calendar,
    read_manifest,
)
from kestrel_models.base import DailySeries, FitError
from kestrel_models.forecaster import FrozenForecaster
from kestrel_validation.forecast_daily import (
    DailyReport,
    IssueState,
    Send,
    data_ready_at,
    issue,
    issue_state,
    missed_sessions,
    open_session,
    record_missed,
    settle,
    void_closed_days,
)
from kestrel_validation.forecast_data import ForwardInputs
from kestrel_validation.forecast_intake import decide_unless_halted
from kestrel_validation.forecast_ledger import (
    ExclusionRequest,
    Fault,
    ForecastIntegrityError,
    ForecastLedger,
    Inputs,
    MissedReason,
)
from kestrel_validation.submissions import Outcome

__all__ = ["Governance", "forecast_pass", "govern_pass", "scoreboard_name"]

Decide = Callable[[bytes], tuple[Outcome, str]]
Alert = Callable[[str, str], None]  # (kind, message): one line the owner is emailed about


def _state(day: date, what: str) -> str:
    return f"state/{day.isoformat()}/{what}.json"


def scoreboard_name(day: date) -> str:
    return f"scoreboard/{day.isoformat()}.json"


class ReadyFile(BaseModel):
    """Governance to forecaster: the registered versions and the excluded sessions."""

    model_config = ConfigDict(frozen=True, extra="forbid")
    session: date
    versions: tuple[str, ...]
    excluded: dict[str, tuple[date, ...]]


@dataclass(frozen=True)
class Governance:
    """What the governance pass is given by its entry point."""

    objects: SnapshotObjects  # the forward bucket
    # (calendar, the day it was fetched, inputs, fault rule) -> the official ledger
    ledger: Callable[[MarketCalendar, date, Inputs, Fault], ForecastLedger]
    switches: KillSwitches
    drain: Callable[[Decide], str | None]  # returns why it stopped early, if it did
    clock: Callable[[], datetime]
    first: date
    lock_minutes: int
    exclusions: Sequence[ExclusionRequest]
    expected: frozenset[str]  # the frozen versions that must all be registered to start
    render: Callable[[ForecastLedger, DailyReport, datetime], str]
    alert: Alert
    workdir: Path  # empty, private to this run


def _no_data(symbol: str, day: date, excluded: Collection[date] = ()) -> DailySeries:  # noqa: ARG001
    raise FitError(f"no snapshot for {day}")


def _no_fault(symbol: str, day: date) -> str | None:  # noqa: ARG001 - protocol signature
    raise FitError(f"no snapshot for {day}")


def _alert_once(g: Governance, day: date, kind: str, message: str) -> int:
    """1 and an alert the first time for ``day``; 0 after. Alerts before marking: a crash
    in between repeats the alert, it never loses it."""
    if g.objects.read(_state(day, f"alerted-{kind}")) is not None:
        return 0
    g.alert(kind, message)
    g.objects.create(_state(day, f"alerted-{kind}"), b"{}")
    return 1


def govern_pass(g: Governance) -> int:
    """0 = nothing wrong (often nothing to do), 1 = something needs the owner."""
    now = g.clock()
    today = MarketCalendar.exchange_date(now)
    known = latest_calendar(g.objects, today)
    if known is None:
        return _alert_once(g, today, "no_calendar", "no recent calendar: nothing can be decided")
    cal = known.calendar
    s = cal.session_on(today)  # raises if the stored calendar does not reach today
    if s is None or now < data_ready_at(s) or g.objects.read(_state(today, "closed")) is not None:
        return 0

    halted_all = g.switches.is_halted()
    if halted_all or g.switches.is_halted(FORECASTING_SCOPE):
        body = json.dumps({"at": now.isoformat(), "global": halted_all}).encode()
        if now <= s.close_utc + timedelta(minutes=g.lock_minutes):
            g.objects.create(_state(today, "halted"), body)  # why the day will be missed
            _alert_once(g, today, "halted", f"forecasting is halted: no forecast from {today}")

    snap = known.snapshot if known.fetched_on == today else None
    if snap is None and now <= s.close_utc + timedelta(minutes=g.lock_minutes):
        return 0  # ingest has not delivered yet; there is nothing to settle or accept
    if snap is None:
        ledger = g.ledger(cal, known.fetched_on, _no_data, _no_fault)
    else:
        fetch_snapshot(g.objects, snap, g.workdir)
        data = ForwardInputs(g.workdir)
        ledger = g.ledger(cal, known.fetched_on, data.history, data.fault)
    return _decide(g, cal, s, snap, ledger, halted_all=halted_all)


def _settle(
    g: Governance, cal: MarketCalendar, s: Session, ledger: ForecastLedger, rep: DailyReport
) -> bool:
    """Void, score, and tell the forecaster what it needs. False if scoring failed."""
    day, ok = s.day, True
    try:
        void_closed_days(ledger, cal)
        settle(rep, ledger=ledger, calendar=cal, inputs=ForwardInputs(g.workdir).history,
               now=g.clock(), exclusions=g.exclusions)  # fmt: skip
    except ForecastIntegrityError:
        raise  # the ledger is broken: stop everything
    except Exception as exc:  # noqa: BLE001 - scoring can wait; today's forecasts cannot
        g.alert("settle_failed", f"{day}: {type(exc).__name__}: {exc}"[:300])
        ok = False
    for v in ledger.voids():
        what = f"{v.session}: the exchange did not open; every forecast for it is void"
        _alert_once(g, v.session, "void", f"{what} (calendar of {v.calendar_fetched_on})")
    st = issue_state(ledger, s)
    ready = ReadyFile(
        session=day, versions=tuple(f.version for f in st.versions),
        excluded={k: tuple(sorted(v)) for k, v in st.excluded.items()},
    )  # fmt: skip
    g.objects.create(_state(day, "ready"), ready.model_dump_json().encode())
    return ok


def _decide(  # noqa: PLR0913 - internal step of govern_pass
    g: Governance,
    cal: MarketCalendar,
    s: Session,
    snap: SnapshotManifest | None,
    ledger: ForecastLedger,
    *,
    halted_all: bool,
) -> int:
    day, rc, scored = s.day, 0, True
    if not g.expected <= set(ledger.versions()) and not ledger.batches():
        # Starting with some of them would lock the others out and miscount the trials.
        return _alert_once(
            g,
            day,
            "not_initialised",
            "not every frozen forecaster is registered: run forecast-init",
        )
    rep = DailyReport(session=day)
    if snap is not None and not halted_all:
        scored = _settle(g, cal, s, ledger, rep)
        rc = 0 if scored else 1

    def halted() -> bool:
        if not g.switches.is_halted(FORECASTING_SCOPE):
            return False
        # Set since this pass began. After the lock the forecast is late, halt or not.
        if g.clock() <= s.close_utc + timedelta(minutes=g.lock_minutes):
            g.objects.create(_state(day, "halted"), b"{}")
            _alert_once(g, day, "halted", f"forecasting is halted: a forecast from {day} was "
                        "refused")  # fmt: skip
        return True

    try:
        stopped = g.drain(lambda raw: decide_unless_halted(raw, ledger, halted))
    except Exception as exc:  # noqa: BLE001 - alerted below; a missed day is still recorded
        stopped = f"the forecast queue cannot be read: {type(exc).__name__}: {exc}"[:300]
    if stopped is not None:
        g.alert("drain_stopped", stopped)
        rc = 1
    for b in ledger.batches():
        if b.data_session == day:
            g.objects.create(_state(day, f"done-{b.version}"), b"{}")

    now = g.clock()
    if now <= s.close_utc + timedelta(minutes=g.lock_minutes):
        return rc
    if ledger.calendar_on is not None and ledger.calendar_on < day:
        rc |= _alert_once(g, day, "calendar_late", f"no calendar fetched on {day}: a missed "
                          "session is recorded once a newer one arrives")  # fmt: skip
    try:
        record_missed(ledger, cal, g.first, now, reason=lambda d: _why(g, cal, d))
    finally:  # also what an interrupted run recorded without telling anybody
        for m in ledger.missed():
            _alert_once(g, m.data_session, "missed", f"{m.data_session}: {len(m.versions)} "
                        f"forecasters missed ({m.reason})")  # fmt: skip
    if snap is None or stopped is not None or not scored or g.switches.is_halted():
        return rc
    rep.missed = missed_sessions(ledger, cal, g.first, now)
    text = g.render(ledger, rep, now)
    body = json.dumps({"day": day.isoformat(), "text": text}, sort_keys=True).encode()
    g.objects.create(scoreboard_name(day), body)
    g.objects.create(_state(day, "closed"), b"{}")
    return rc


def _why(g: Governance, cal: MarketCalendar, day: date) -> MissedReason:
    if g.objects.read(_state(day, "halted")) is not None:
        return "halted"
    s, m = cal.session_on(day), read_manifest(g.objects, day)
    if s is None or m is None or m.created_at > s.close_utc + timedelta(minutes=g.lock_minutes):
        return "no_data"
    return "late"


UNSENT: Final = "governance has not settled this session yet"


def forecast_pass(  # noqa: PLR0913 - keyword-only wiring
    *,
    objects: SnapshotObjects,
    frozen: Sequence[FrozenForecaster],
    switches: KillSwitches,
    send: Send,
    clock: Callable[[], datetime],
    lock_minutes: int,
    workdir: Path,
    settings_hash: str | None = None,
) -> DailyReport:
    """``send`` publishes to the forecast topic. Nothing here can touch the ledger."""
    now = clock()
    today = MarketCalendar.exchange_date(now)
    rep = DailyReport(session=None)
    snap = read_manifest(objects, today)
    if snap is None:
        return rep
    cal = snap.calendar()
    s = open_session(cal, now, lock_minutes)
    if s is None:
        return rep
    rep.session = today
    if switches.is_halted(FORECASTING_SCOPE):
        rep.waiting["all"] = "forecasting is halted"  # governance alerts the owner, once
        return rep
    raw = objects.read(_state(today, "ready"))
    if raw is None:
        rep.waiting["all"] = UNSENT
        return rep
    ready = ReadyFile.model_validate_json(raw)
    known = {f.version: f for f in frozen}
    if ready.session != today or not set(ready.versions) <= set(known):
        raise ForecastIntegrityError("governance registered versions this image does not hold")
    done = frozenset(v for v in ready.versions
                     if objects.read(_state(today, f"done-{v}")) is not None)  # fmt: skip
    if done == set(ready.versions):
        return rep
    fetch_snapshot(objects, snap, workdir)
    state = IssueState(
        versions=tuple(known[v] for v in ready.versions),
        done=done,
        excluded={k: frozenset(v) for k, v in ready.excluded.items()},
    )
    issue(rep, state=state, calendar=cal, session=s, inputs=ForwardInputs(workdir).history,
          send=send, clock=clock, settings_hash=settings_hash)  # fmt: skip
    return rep
