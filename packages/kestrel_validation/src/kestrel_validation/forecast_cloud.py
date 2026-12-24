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
``state/{day}/halted.json``, ``state/{day}/stopped.json`` (why a day was stopped),
``state/{day}/checked.json`` (its data is fine), ``state/{day}/closed.json``,
``state/{day}/last-ok.json`` (ingest can build on the last snapshot),
``scoreboard/{day}.json``,
``state/{day}/alerted-{kind}.json`` (an alert that must not repeat every ten minutes).
Both passes may run any number of times; idle ones leave before opening the ledger.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict

from kestrel_core.kill_switch import FORECASTING_SCOPE, KillSwitches
from kestrel_core.market_calendar import MarketCalendar, Session
from kestrel_lake.schemas import LakeError, WrongFeed
from kestrel_lake.snapshot import (
    SnapshotManifest,
    SnapshotObjects,
    check_snapshot,
    fetch_snapshot,
    latest_calendar,
    latest_manifest,
    read_manifest,
)
from kestrel_models.base import DailySeries, FitError
from kestrel_models.forecaster import FrozenForecaster
from kestrel_validation import forecast_settings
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
from kestrel_validation.forecast_intake import HALTED, decide_unless_halted, sender, shown
from kestrel_validation.forecast_ledger import (
    ExclusionRequest,
    Fault,
    ForecastIntegrityError,
    ForecastLedger,
    Inputs,
    MissedReason,
)
from kestrel_validation.forecast_limits import LIMITS
from kestrel_validation.ladder import SYMBOLS
from kestrel_validation.submissions import Outcome

__all__ = ["Governance", "PassReport", "forecast_pass", "govern_pass", "scoreboard_name"]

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


class _Stopped(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    reason: MissedReason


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
    warn: Alert  # a log line at WARNING, no email
    workdir: Path  # empty, private to this run
    blocked: str | None = None  # the settings are not the reviewed ones: accept nothing
    bad_snapshots: frozenset[date] = frozenset()  # declared bad by the owner


def _no_data(symbol: str, day: date, excluded: Collection[date] = ()) -> DailySeries:  # noqa: ARG001
    raise FitError(f"no snapshot for {day}")


def _no_fault(symbol: str, day: date) -> str | None:  # noqa: ARG001 - protocol signature
    raise FitError(f"no snapshot for {day}")


def _remembered(data: ForwardInputs) -> Inputs:
    """``data.history``, built once per pass for the same question: the files under it do
    not change while a pass runs, and building it from one-minute bars is slow."""
    seen: dict[tuple[str, date, frozenset[date]], DailySeries] = {}

    def history(symbol: str, through: date, excluded: Collection[date] = ()) -> DailySeries:
        key = (symbol, through, frozenset(excluded))
        if key not in seen:
            seen[key] = data.history(symbol, through, excluded)
        return seen[key]

    return history


def _alert_once(g: Governance, day: date, kind: str, message: str) -> int:
    """1 and an alert the first time for ``day``; 0 after. Alerts before marking: a crash
    in between repeats the alert, it never loses it."""
    if g.objects.read(_state(day, f"alerted-{kind}")) is not None:
        return 0
    g.alert(kind, message)
    g.objects.create(_state(day, f"alerted-{kind}"), b"{}")
    return 1


@dataclass
class PassReport:
    """What one governance pass did, for its log line."""

    rc: int = 0  # 0 = nothing wrong (often nothing to do), 1 = something needs the owner
    accepted: int = 0
    rejected: int = 0
    missed: int = 0
    scored: int = 0
    chain: Literal["ok", "broken", "not read"] = "not read"

    def line(self) -> str:
        if self.chain == "not read":
            return "idle, chain not read"
        return (f"accepted {self.accepted}, rejected {self.rejected}, missed {self.missed}, "
                f"scored {self.scored}, chain {self.chain}")  # fmt: skip


def _mark(g: Governance, day: date, reason: MissedReason) -> None:
    """Why ``day`` was stopped, in case a forecast from it ends up missing. The first
    reason stays: it is what broke the day."""
    g.objects.create(_state(day, "stopped"), json.dumps({"reason": reason}).encode())


def govern_pass(g: Governance) -> PassReport:
    out = PassReport()
    try:
        _pass(g, out)
    except ForecastIntegrityError as exc:
        # The miss cannot be a ledger entry now. The mark keeps the reason, and the entry
        # follows from the first pass after the owner's repair.
        day = MarketCalendar.exchange_date(g.clock())
        _mark(g, day, "chain_broken")
        g.alert("chain_broken", f"{day}: the ledger cannot be used; nothing is accepted, "
                f"recorded or scored: {exc}"[:300])  # fmt: skip
        out.rc, out.chain = 1, "broken"
    return out


def _pass(g: Governance, out: PassReport) -> None:
    now = g.clock()
    today = MarketCalendar.exchange_date(now)
    known = latest_calendar(g.objects, today)
    if known is None:
        out.rc = _alert_once(g, today, "no_calendar", "no recent calendar: nothing can be decided")
        return
    if known.fetched_on != today or known.snapshot is None:  # else ingest builds on today's
        out.rc |= _check_last(g, today)
    cal = known.calendar
    s = cal.session_on(today)  # raises if the stored calendar does not reach today
    if s is None or now < data_ready_at(s) or g.objects.read(_state(today, "closed")) is not None:
        return
    in_time = now <= s.close_utc + timedelta(minutes=g.lock_minutes)

    halted_all = g.switches.is_halted()
    if in_time and (halted_all or g.switches.is_halted(FORECASTING_SCOPE)):
        body = json.dumps({"at": now.isoformat(), "global": halted_all}).encode()
        g.objects.create(_state(today, "halted"), body)  # why the day will be missed
        _alert_once(g, today, "halted", f"forecasting is halted: no forecast from {today}")

    snap = known.snapshot if known.fetched_on == today else None
    if g.blocked is not None:
        _mark(g, today, "settings_mismatch")
        _alert_once(g, today, "settings_mismatch", f"{today}: no forecast is accepted and "
                    f"nothing is scored: {g.blocked}")  # fmt: skip
        snap, out.rc = None, 1
    if snap is not None and not _fetched(g, today, snap):
        snap, out.rc = None, 1
    if snap is None and in_time:
        return  # ingest has not delivered yet; there is nothing to settle or accept
    if snap is None:
        inputs: Inputs = _no_data
        ledger = g.ledger(cal, known.fetched_on, inputs, _no_fault)
    else:
        data = ForwardInputs(g.workdir)
        inputs = _remembered(data)
        ledger = g.ledger(cal, known.fetched_on, inputs, data.fault)
        out.rc |= _check_data(g, today, data.fault, inputs, ledger)
    settle_with = None if snap is None or halted_all else inputs
    _decide(g, cal, s, ledger, out, inputs=settle_with, complete=snap is not None)
    ledger.entries()  # verified once more, with what this pass added
    out.chain = "ok"


def _check_last(g: Governance, today: date) -> int:
    """Ingest builds on the newest earlier snapshot, so a bad one stops it for good. Say so
    on every day it lasts, weekends too. Once a day is enough: snapshots do not change."""
    if g.objects.read(_state(today, "last-ok")) is not None:
        return 0
    try:
        m = latest_manifest(g.objects, today - timedelta(days=1), skip=g.bad_snapshots)
        if m is not None:
            check_snapshot(g.objects, m)
    except LakeError as exc:
        return _alert_once(g, today, "ingest_stuck", f"{today}: no new data can be sealed: {exc}. "
                           "RUNBOOK: Bad sealed snapshot"[:400])  # fmt: skip
    g.objects.create(_state(today, "last-ok"), b"{}")
    return 0


def _fetched(g: Governance, day: date, snap: SnapshotManifest) -> bool:
    try:
        fetch_snapshot(g.objects, snap, g.workdir)
    except LakeError as exc:
        _mark(g, day, "wrong_feed" if isinstance(exc, WrongFeed) else "incomplete_data")
        _alert_once(g, day, "bad_snapshot", f"{day}: no forecast is accepted: {exc}"[:300])
        return False
    return True


def _check_data(
    g: Governance, day: date, fault_of: Fault, inputs: Inputs, ledger: ForecastLedger
) -> int:
    """Say why today's data cannot be forecast from. The refusing itself is done where the
    data is used: by the forecaster, by the ledger and by the scorer."""
    if g.objects.read(_state(day, "checked")) is not None:
        return 0  # a sealed snapshot does not change, so once is enough
    found: dict[str, MissedReason] = {}
    for sym in SYMBOLS:
        try:
            wrong = LIMITS.problem(inputs(sym, day, ledger.excluded(sym)))
        except FitError:
            # Today's bars, or an older or excluded session that was reported on its own day.
            fault = fault_of(sym, day)
            if fault is not None:
                found[f"{sym}: {fault}"] = "incomplete_data"
            continue
        if wrong is not None:
            found[wrong] = "out_of_range"
    if not found:
        g.objects.create(_state(day, "checked"), b"{}")
        return 0
    _mark(g, day, next(iter(found.values())))
    return _alert_once(g, day, "bad_data", f"{day}: {'; '.join(found)}"[:400])


def _settle(  # noqa: PLR0913, PLR0917 - internal step of govern_pass
    g: Governance, cal: MarketCalendar, s: Session, ledger: ForecastLedger, rep: DailyReport,
    inputs: Inputs,
) -> bool:  # fmt: skip
    """Void, score, and tell the forecaster what it needs. False if something is wrong."""
    day, ok = s.day, True
    try:
        void_closed_days(ledger, cal)
        settle(rep, ledger=ledger, calendar=cal, inputs=inputs,
               now=g.clock(), exclusions=g.exclusions)  # fmt: skip
    except ForecastIntegrityError:
        raise  # the ledger is broken: stop everything
    except Exception as exc:  # noqa: BLE001 - scoring can wait; today's forecasts cannot
        g.alert("settle_failed", f"{day}: {type(exc).__name__}: {exc}"[:300])
        ok = False
    for v in ledger.voids():
        what = f"{v.session}: the exchange did not open; every forecast for it is void"
        _alert_once(g, v.session, "void", f"{what} (calendar of {v.calendar_fetched_on})")
    for d, why in rep.unresolved.items():
        _alert_once(g, d, "unresolved", f"{d} cannot be scored yet: {why}"[:300])
    refused = [f"{k}: {why}" for k, why in rep.refused.items() if "too early" not in why]
    if refused:
        _alert_once(g, day, "exclusion_refused", "; ".join(refused)[:300])
    st = issue_state(ledger, s)
    ready = ReadyFile(
        session=day, versions=tuple(f.version for f in st.versions),
        excluded={k: tuple(sorted(v)) for k, v in st.excluded.items()},
    )  # fmt: skip
    g.objects.create(_state(day, "ready"), ready.model_dump_json().encode())
    return ok


def _drain(g: Governance, s: Session, ledger: ForecastLedger, out: PassReport) -> str | None:
    """Judge the queue. Every rejection is logged with its reason, and all of a pass go into
    one alert. It also fails the run: a second, separate email policy watches that."""
    day = s.day
    names = {f.forecaster_id for f in ledger.versions().values()}
    refused: list[str] = []

    def halted() -> bool:
        if not g.switches.is_halted(FORECASTING_SCOPE):
            return False
        # Set since this pass began. After the lock the forecast is late, halt or not.
        if g.clock() <= s.close_utc + timedelta(minutes=g.lock_minutes):
            g.objects.create(_state(day, "halted"), b"{}")
            _alert_once(g, day, "halted", f"forecasting is halted: a forecast from {day} was "
                        "refused")  # fmt: skip
        return True

    def judge(raw: bytes) -> tuple[Outcome, str]:
        outcome, why = decide_unless_halted(raw, ledger, halted)
        if outcome is Outcome.RECORDED and why == "batch":
            out.accepted += 1
        elif outcome is Outcome.REFUSED:
            out.rejected += 1
            who, session = sender(raw, names)
            text = f"{who}: {shown(why)}"
            g.warn("forecast_rejected", f"{day}: {text}")
            refused.append(text)
            covered = why == HALTED or why.startswith("late")  # the day has its own reason
            if session == day.isoformat() and not covered:
                _mark(g, day, _reason_of(why))
        return outcome, why

    try:
        stopped = g.drain(judge)
    except Exception as exc:  # noqa: BLE001 - alerted below; a missed day is still recorded
        stopped = f"the forecast queue cannot be read: {type(exc).__name__}: {exc}"[:300]
    if refused:
        g.alert("forecast_rejected", f"{day}: {'; '.join(refused)}"[:400])
        out.rc = 1
    if stopped is not None:
        g.alert("drain_stopped", stopped)
        out.rc = 1
    return stopped


def _reason_of(refusal: str) -> MissedReason:
    if refusal.startswith("settings mismatch"):
        return "settings_mismatch"
    return "out_of_range" if refusal.startswith("out of range") else "rejected"


def _decide(  # noqa: PLR0913 - internal step of govern_pass
    g: Governance,
    cal: MarketCalendar,
    s: Session,
    ledger: ForecastLedger,
    out: PassReport,
    *,
    inputs: Inputs | None,
    complete: bool,
) -> None:
    """``inputs`` is None if nothing may be scored now; ``complete``: today's data is in."""
    day, settled = s.day, True
    if not g.expected <= set(ledger.versions()) and not ledger.batches():
        # Starting with some of them would lock the others out and miscount the trials.
        out.rc |= _alert_once(
            g,
            day,
            "not_initialised",
            "not every frozen forecaster is registered: run forecast-init",
        )
        return
    rep = DailyReport(session=day)
    if inputs is not None:
        settled = _settle(g, cal, s, ledger, rep, inputs)
        out.scored = len(rep.resolved)
        out.rc |= 0 if settled else 1
    stopped = _drain(g, s, ledger, out)
    for b in ledger.batches():
        if b.data_session == day:
            g.objects.create(_state(day, f"done-{b.version}"), b"{}")

    now = g.clock()
    if now <= s.close_utc + timedelta(minutes=g.lock_minutes):
        return
    if ledger.calendar_on is not None and ledger.calendar_on < day:
        out.rc |= _alert_once(g, day, "calendar_late", f"no calendar fetched on {day}: a missed "
                              "session is recorded once a newer one arrives")  # fmt: skip
    try:
        out.missed = len(record_missed(ledger, cal, g.first, now, reason=lambda d: _why(g, cal, d)))
    finally:  # also what an interrupted run recorded without telling anybody
        for m in ledger.missed():
            _alert_once(g, m.data_session, "missed", f"{m.data_session}: {len(m.versions)} "
                        f"forecasters missed ({m.reason})")  # fmt: skip
    if not complete or stopped is not None or not settled or g.switches.is_halted():
        return
    rep.missed = missed_sessions(ledger, cal, g.first, now)
    text = g.render(ledger, rep, now)
    body = json.dumps(
        {"day": day.isoformat(), "text": text, "scores": "hidden"}, sort_keys=True
    ).encode()
    g.objects.create(scoreboard_name(day), body)
    g.objects.create(_state(day, "closed"), b"{}")


# What B1 calls the reasons it can read but does not write.
_OLD_NAME: Final[dict[MissedReason, MissedReason]] = {
    "wrong_feed": "no_data", "incomplete_data": "no_data", "rejected": "late",
    "settings_mismatch": "late", "out_of_range": "late", "chain_broken": "late",
}  # fmt: skip


def _why(g: Governance, cal: MarketCalendar, day: date) -> MissedReason:
    why = _cause(g, cal, day)
    return why if forecast_settings.WRITE_NEW_FORMAT else _OLD_NAME.get(why, why)


def _cause(g: Governance, cal: MarketCalendar, day: date) -> MissedReason:
    if g.objects.read(_state(day, "halted")) is not None:
        return "halted"
    raw = g.objects.read(_state(day, "stopped"))
    if raw is not None:
        return _Stopped.model_validate_json(raw).reason
    try:
        s, m = cal.session_on(day), read_manifest(g.objects, day)
    except LakeError:  # must not keep every later day from being recorded
        return "incomplete_data"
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
