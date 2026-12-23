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
``state/{day}/halted.json``, ``state/{day}/closed.json``, ``scoreboard/{day}.json``.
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
    latest_manifest,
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
    ledger: Callable[[MarketCalendar, Inputs, Fault], ForecastLedger]
    switches: KillSwitches
    drain: Callable[[Decide], str | None]  # returns why it stopped early, if it did
    clock: Callable[[], datetime]
    first: date
    lock_minutes: int
    exclusions: Sequence[ExclusionRequest]
    render: Callable[[ForecastLedger, DailyReport, datetime], str]
    alert: Alert
    workdir: Path  # empty, private to this run


def _no_data(symbol: str, day: date, excluded: Collection[date] = ()) -> DailySeries:  # noqa: ARG001
    raise FitError(f"no snapshot for {day}")


def _no_fault(symbol: str, day: date) -> str | None:  # noqa: ARG001 - protocol signature
    raise FitError(f"no snapshot for {day}")


def govern_pass(g: Governance) -> int:
    """0 = nothing wrong (often nothing to do), 1 = something needs the owner."""
    now = g.clock()
    today = MarketCalendar.exchange_date(now)
    latest = latest_manifest(g.objects, today)
    if latest is None:
        g.alert("no_calendar", "no snapshot in the last 14 days: nothing can be decided")
        return 1
    cal = latest.calendar()
    s = cal.session_on(today)  # raises if the stored calendar does not reach today
    if s is None or now < data_ready_at(s) or g.objects.read(_state(today, "closed")) is not None:
        return 0

    halted_all = g.switches.is_halted()
    if halted_all or g.switches.is_halted(FORECASTING_SCOPE):
        body = json.dumps({"at": now.isoformat(), "global": halted_all}).encode()
        in_time = now <= s.close_utc + timedelta(minutes=g.lock_minutes)
        if in_time and g.objects.create(_state(today, "halted"), body):
            g.alert("halted", f"forecasting is halted: no forecast from {today}")

    snap = latest if latest.session == today else None
    if snap is None and now <= s.close_utc + timedelta(minutes=g.lock_minutes):
        return 0  # ingest has not delivered yet; there is nothing to settle or accept
    if snap is None:
        ledger = g.ledger(cal, _no_data, _no_fault)
    else:
        fetch_snapshot(g.objects, snap, g.workdir)
        data = ForwardInputs(g.workdir)
        ledger = g.ledger(cal, data.history, data.fault)
    return _decide(g, cal, s, snap, ledger, halted_all=halted_all)


def _decide(  # noqa: PLR0913 - internal step of govern_pass
    g: Governance,
    cal: MarketCalendar,
    s: Session,
    snap: SnapshotManifest | None,
    ledger: ForecastLedger,
    *,
    halted_all: bool,
) -> int:
    day, rc = s.day, 0
    if not ledger.versions():
        g.alert("not_initialised", "the ledger has no registered forecaster: run init first")
        return 1
    rep = DailyReport(session=day)
    if snap is not None and not halted_all:
        data = ForwardInputs(g.workdir)
        settle(rep, ledger=ledger, calendar=cal, inputs=data.history, now=g.clock(),
               exclusions=g.exclusions)  # fmt: skip
        st = issue_state(ledger, s)
        ready = ReadyFile(
            session=day, versions=tuple(f.version for f in st.versions),
            excluded={k: tuple(sorted(v)) for k, v in st.excluded.items()},
        )  # fmt: skip
        g.objects.create(_state(day, "ready"), ready.model_dump_json().encode())

    def halted() -> bool:
        return g.switches.is_halted(FORECASTING_SCOPE)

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
    for m in record_missed(ledger, cal, g.first, now, reason=lambda d: _why(g, cal, d)):
        g.alert("missed", f"{m.data_session}: {len(m.versions)} forecasters missed ({m.reason})")
    if snap is None or halted_all or stopped is not None:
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
        rep.problem = "forecasting is halted"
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
          send=send, clock=clock)  # fmt: skip
    return rep
