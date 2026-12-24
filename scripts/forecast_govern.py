"""Governance's side of the official forecast ledger (Phase 5A.2b). Not an entry point:
``scripts/governance_job.py`` is the one governance entry point. It checks the identity,
opens the ledger stores and hands them to ``run``; nothing here can open them.

    python -m scripts.governance_job forecast-govern    # settle, drain, record, score

Owner only, as one-off executions of the same Cloud Run job (RUNBOOK):

    ... forecast-init                       register ladder runs and forecasters, once
    ... forecast-verify                     state of the ledger and its checkpoint
    ... forecast-check-access               prove what kst-governance can and cannot do
    ... forecast-repair --seq N --hash H    add the one missing checkpoint (F47)
"""

from __future__ import annotations

import argparse
import json
import tempfile
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any, Final

from scripts import forecast_access
from scripts import forecast_cloud as fc
from scripts.forecast_render import digest_lines

from kestrel_core.audit import AuditLog
from kestrel_core.market_calendar import MarketCalendar
from kestrel_gcp.identity import subscriber_client
from kestrel_gcp.submissions_pubsub import drain
from kestrel_lake.forward import load_forward_policy
from kestrel_validation import forecast_settings
from kestrel_validation.chain_store import AppendOnlyAnchor, Objects
from kestrel_validation.forecast_cloud import Governance, govern_pass
from kestrel_validation.forecast_freeze import load_cuts, load_forecasters
from kestrel_validation.forecast_intake import VersionMessage, decide_forecast
from kestrel_validation.forecast_ledger import (
    Fault,
    ForecastLedger,
    ForecastRefused,
    Inputs,
    forecast_store,
    load_alpha_plan,
    load_exclusions,
)
from kestrel_validation.forecast_repair import inspect_ledger, repair_checkpoint
from kestrel_validation.submissions import Outcome

HEADS: Final = "heads/forecasts/"  # create-only, in the governance-ledger bucket
COMMANDS: Final = ("forecast-govern", "forecast-init", "forecast-verify",
                   "forecast-check-access", "forecast-repair")  # fmt: skip

Stores = tuple[Objects, AuditLog]


def add_commands(sub: Any) -> None:
    for name in COMMANDS[:-1]:
        sub.add_parser(name)
    r = sub.add_parser(COMMANDS[-1])
    r.add_argument("--seq", type=int, required=True)
    r.add_argument("--hash", required=True)


def run(args: argparse.Namespace, open_stores: Callable[[], Stores]) -> int:
    """One command on the stores governance_job opens. Any error alerts and exits 1."""
    try:
        if args.cmd == "forecast-check-access":
            return forecast_access.run("govern", fc.access_cloud(fc.load_config()), fc.info)
        opened = open_stores()
        if args.cmd == "forecast-govern":
            return _govern(fc.load_config(), opened)
        if args.cmd == "forecast-init":
            return _init(opened)
        if args.cmd == "forecast-verify":
            return _verify(opened)
        return _repair(opened, args.seq, args.hash)
    except Exception as exc:  # noqa: BLE001 - fail closed, and tell the owner
        fc.alert("job_failed", f"{args.cmd}: {type(exc).__name__}: {exc}")
        return 1


def _drain(cfg: fc.CloudConfig, decide: Callable[[bytes], tuple[Outcome, str]]) -> str | None:
    sub = subscriber_client(None)
    path = sub.subscription_path(cfg.project, cfg.forecast_subscription)
    return drain(sub, path, decide).stopped


def _ledger(
    opened: Stores, calendar: MarketCalendar, on: date | None, inputs: Inputs, fault: Fault
) -> ForecastLedger:
    objects, audit = opened
    return ForecastLedger(
        forecast_store(objects), anchor=AppendOnlyAnchor(objects, HEADS), clock=fc.CLOCK,
        audit=audit, calendar=calendar, inputs=inputs, fault=fault, plan=load_alpha_plan(),
        vol_cut=load_cuts(fc.CONFIG),
        approved={f.version for f in load_forecasters(fc.CONFIG)}.__contains__,
        calendar_on=on, settings_hash=_own_settings(),
        require_settings=forecast_settings.WRITE_NEW_FORMAT,
    )  # fmt: skip


def _own_settings() -> str | None:
    """None if the reviewed file is unusable: then every new forecast is refused."""
    try:
        return forecast_settings.recorded_settings(fc.CONFIG).sha256
    except forecast_settings.SettingsMismatch:
        return None


def _blocked() -> str | None:
    """Governance goes on under a mismatch, only to refuse and to record the miss."""
    try:
        fc.new_settings_hash()
    except forecast_settings.SettingsMismatch as exc:
        return str(exc)
    return None


def _govern(cfg: fc.CloudConfig, opened: Stores) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        out = govern_pass(Governance(
            objects=fc.forward_objects(cfg),
            ledger=lambda cal, on, inputs, fault: _ledger(opened, cal, on, inputs, fault),
            switches=fc.switches(cfg),
            drain=lambda decide: _drain(cfg, decide), clock=fc.CLOCK.now,
            first=load_forward_policy().forward_start,
            lock_minutes=load_alpha_plan().lock_minutes, exclusions=load_exclusions(),
            expected=frozenset(f.version for f in load_forecasters(fc.CONFIG)),
            render=lambda led, rep, now: "\n".join(digest_lines(led, rep, now, counted=True)),
            alert=fc.alert, warn=fc.warn, workdir=Path(tmp), blocked=_blocked(),
            bad_snapshots=fc.bad_snapshots(),
        ))  # fmt: skip
    word = "pass complete" if out.rc == 0 else "pass needs attention"
    fc.info("govern_ran", f"{word}: {out.line()}")
    return out.rc


class _NoCalendar:
    def fetch(self, start: Any, end: Any) -> Any:  # noqa: ARG002 - protocol signature
        raise RuntimeError("this command needs no calendar")


def _none(*_a: Any) -> Any:
    raise RuntimeError("this command reads no market data")


def _init(opened: Stores) -> int:
    ledger = _ledger(opened, MarketCalendar(_NoCalendar()), None, _none, _none)
    frozen = load_forecasters(fc.CONFIG)
    if {f.version for f in frozen} <= set(ledger.versions()):
        fc.info("init", "REFUSED: every frozen forecaster is already registered")
        return 2
    # Safe to run again after an interruption: only what is missing is added, and the
    # ledger itself refuses anything not reviewed or too late.
    have = [e.body["report"] for e in ledger.entries() if e.kind == "ladder"]
    reports = fc.CONFIG / "governance" / "ladder_reports"
    files = [p for kind in ("variance", "prob_up")
             for p in sorted(reports.glob(f"ladder-{kind}-*.json"))]  # fmt: skip
    for p in files:
        report = json.loads(p.read_text())
        if report not in have:
            ledger.record_ladder(actor="owner-init", report=report)
    rc = 0
    for f in frozen:
        msg = VersionMessage(actor="owner-init", body=f).model_dump_json().encode()
        outcome, why = decide_forecast(msg, ledger)
        fc.info("init", f"{f.forecaster_id}: {outcome.value} {why}")
        if outcome is Outcome.REFUSED:
            rc = 2
    fc.info("init", f"{len(files)} ladder runs, {len(ledger.versions())} forecasters, "
                    f"{ledger.trial_count()} trials")  # fmt: skip
    return rc


def _verify(opened: Stores) -> int:
    objects, _ = opened
    s = inspect_ledger(forecast_store(objects), AppendOnlyAnchor(objects, HEADS))
    fc.info("verify", f"{s.status}: entries={s.entries} head={s.head} "
                      f"checkpoint={s.checkpoint}; {s.detail}")  # fmt: skip
    return 0 if s.status == "ok" else 1


def _repair(opened: Stores, seq: int, entry_hash: str) -> int:
    objects, audit = opened
    try:
        s = repair_checkpoint(
            forecast_store(objects), AppendOnlyAnchor(objects, HEADS), seq=seq,
            entry_hash=entry_hash, actor="owner-repair", audit=audit, clock=fc.CLOCK,
        )  # fmt: skip
    except ForecastRefused as exc:
        fc.info("repair", f"REFUSED: {exc}")
        return 2
    fc.info("repair", f"{s.status}: {s.detail}")
    return 0 if s.status == "ok" else 1
