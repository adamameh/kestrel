"""Forecast job, LOCAL REHEARSAL (Phase 5A.2). The ledger it writes does not count.

    uv run python -m kestrel_validation.ladder        # 1. model ladder (pre-holdout data)
    uv run python scripts/forecast_job.py freeze      # 2. fit once; review the files in git
    uv run python scripts/forecast_job.py init        # 3. register them in the rehearsal ledger
    uv run python scripts/forecast_job.py run         # 4. daily, 20-60 minutes after the close

``run`` downloads the forward lane (Alpaca market data, read only), resolves, issues,
and PRINTS the Slack digest; it posts nothing. ``--no-download`` uses stored data.
freeze and init need no network. No Pub/Sub, no cloud ledger, no orders, no LLM.

The official ledger starts only on Cloud Run, as kst-governance itself (owner).
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from kestrel_alerts.forecast_digest import ForecastRow, render_forecast_digest
from kestrel_core.clock import SystemClock
from kestrel_core.config import load_settings
from kestrel_core.market_calendar import MarketCalendar
from kestrel_ingest.alpaca_calendar import AlpacaCalendarSource
from kestrel_ingest.alpaca_http import ReadOnlyAlpacaClient
from kestrel_ingest.credentials import load_data_credentials
from kestrel_ingest.downloader import run_download
from kestrel_lake.forward import FORWARD_ROOT, load_forward_policy
from kestrel_models import DailySeries
from kestrel_validation.chain_store import CheckpointAnchor
from kestrel_validation.forecast_daily import DailyReport, data_ready_at, run_daily
from kestrel_validation.forecast_data import ForwardInputs
from kestrel_validation.forecast_freeze import (
    freeze_all,
    load_cuts,
    load_forecasters,
    passed_models,
    write_frozen,
)
from kestrel_validation.forecast_intake import VersionMessage, decide_forecast
from kestrel_validation.forecast_ledger import (
    FileObjects,
    ForecastLedger,
    forecast_store,
    load_alpha_plan,
    load_exclusions,
)
from kestrel_validation.forecast_scorer import score
from kestrel_validation.ladder import OUT_DIR, SYMBOLS, load_daily
from kestrel_validation.ladder_calibration import load_cutoffs
from kestrel_validation.local_audit import JsonlAuditLog
from kestrel_validation.submissions import Outcome

REPO = Path(__file__).resolve().parents[1]
CONFIG = REPO / "config"
REHEARSAL = REPO / "data" / "forecast_rehearsal"
MAX_REQUESTS = 60  # one daily pull is about 15 requests
CLOCK = SystemClock()


def _out(line: str) -> None:
    sys.stdout.write(line + "\n")


def _reports(*, every: bool = False) -> list[dict[str, Any]]:
    """The newest ladder report of each kind, or every run ever kept (for the ledger)."""
    out: list[dict[str, Any]] = []
    for kind in ("variance", "prob_up"):
        files = sorted((REPO / OUT_DIR).glob(f"ladder-{kind}-*.json"))
        if not files:
            raise SystemExit(f"no {kind} ladder report: run the ladder first")
        out += [json.loads(p.read_text()) for p in (files if every else files[-1:])]
    return out


def _ledger(calendar: MarketCalendar) -> ForecastLedger:
    objects = FileObjects(REHEARSAL)
    return ForecastLedger(
        forecast_store(objects), anchor=CheckpointAnchor(objects, "head.json"), clock=CLOCK,
        audit=JsonlAuditLog(REHEARSAL / "audit.jsonl", CLOCK), calendar=calendar,
        inputs=ForwardInputs().history, fault=ForwardInputs().fault,
        plan=load_alpha_plan(), vol_cut=load_cuts(CONFIG),
        approved={f.version for f in load_forecasters(CONFIG)}.__contains__,
    )  # fmt: skip


def _series() -> list[DailySeries]:
    with ProcessPoolExecutor(len(SYMBOLS)) as ex:
        return list(ex.map(load_daily, SYMBOLS))


def cmd_freeze() -> int:
    reports, series = _reports(), _series()
    if any(r["data_hashes"] != {s.symbol: s.data_hash() for s in series} for r in reports):
        _out("REFUSED: the ladder ran on other data; run it again")
        return 2
    # Refuses a report judged with cutoffs other than config/governance's.
    cuts, fs = freeze_all(series, passed_models(reports, load_cutoffs()))
    write_frozen(cuts, fs, CONFIG)
    for f in fs:
        _out(f"{f.forecaster_id}: {', '.join(f.targets)} version {f.version[:12]}")
    return 0


class _NoCalendar:
    def fetch(self, start: Any, end: Any) -> Any:  # noqa: ARG002 - protocol signature
        raise RuntimeError("registration needs no calendar")


def cmd_init() -> int:
    ledger = _ledger(MarketCalendar(_NoCalendar()))
    if ledger.entries():
        _out("REFUSED: the rehearsal ledger already has entries")
        return 2
    for r in _reports(every=True):
        ledger.record_ladder(actor="forecast-job", report=r)
    rc = 0
    for f in load_forecasters(CONFIG):
        msg = VersionMessage(actor="forecast-job", body=f).model_dump_json().encode()
        outcome, why = decide_forecast(msg, ledger)
        _out(f"{f.forecaster_id}: {outcome.value} {why}")
        if outcome is not Outcome.RECORDED:
            rc = 2  # a missing reference would silently leave its target untested
    _out(f"rehearsal trials: {ledger.trial_count()}")
    return rc


def _digest(ledger: ForecastLedger, rep: DailyReport, now: datetime) -> list[str]:
    said: dict[tuple[str, str], list[str]] = {}
    for run in ledger.checkpoint_runs():
        for c in run.tests:
            word = "yes" if c.beats_baseline else "no"
            said.setdefault((c.version, c.target), []).append(
                f"{word} at day {run.days} (p={c.p:.4f})")  # fmt: skip
    verdict = {k: ", ".join(v) for k, v in said.items()}
    rows = [ForecastRow(
        s.forecaster_id, s.target, s.days, s.unresolved,
        rep.missed.get(s.forecaster_id, 0) + s.excluded,
        s.brier, s.log_loss, s.hit_rate, s.base_rate, s.qlike, s.mse,
        verdict.get((s.version, s.target)),
    ) for s in score(ledger)]  # fmt: skip
    notes = [f"{k} is warming up ({v})" for k, v in rep.waiting.items()]
    notes += [f"{k} was refused: {v}" for k, v in rep.refused.items()]
    notes += [f"{d} is unresolved: {v}" for d, v in rep.unresolved.items()]
    for x in ledger.exclusions():
        notes.append(f"{x.symbol} {x.session} is excluded, its forecasts count as missing: "
                     f"{x.fault} (approved by {x.approved_by} {x.approved_on})")  # fmt: skip
    if rep.problem:
        notes.append(rep.problem)
    day = rep.session or MarketCalendar.exchange_date(now)
    return render_forecast_digest(day, rows, notes, now, counted=False)


def _client(project: str) -> ReadOnlyAlpacaClient:
    return ReadOnlyAlpacaClient(load_data_credentials(project), max_requests=MAX_REQUESTS)


def cmd_run(*, download: bool) -> int:
    settings = load_settings()  # paper mode assertion
    if not settings.gcp_project_id:
        raise SystemExit("set KESTREL_GCP_PROJECT_ID")
    first = load_forward_policy().forward_start
    with _client(settings.gcp_project_id) as client:
        calendar = MarketCalendar(AlpacaCalendarSource(client))
        now = CLOCK.now()
        today = calendar.exchange_date(now)
        s = calendar.session_on(today)
        last = today if s is not None and now >= data_ready_at(s) else today - timedelta(days=1)
        if download and last >= first:
            run_download(client, FORWARD_ROOT, symbols=list(SYMBOLS), start=first, end=last,
                         feed="sip", now=CLOCK.now)  # fmt: skip
        ledger = _ledger(calendar)
        rep = run_daily(
            ledger=ledger, calendar=calendar, inputs=ForwardInputs().history,
            send=lambda raw: decide_forecast(raw, ledger), clock=CLOCK.now, first=first,
            exclusions=load_exclusions(),
        )  # fmt: skip
        _out(f"issued {rep.issued or 'nothing'}; resolved {[str(d) for d in rep.resolved]}")
        _out("--- Slack digest (dry run, not sent) ---")
        for line in _digest(ledger, rep, CLOCK.now()):
            _out(line)
    return 1 if rep.problem or rep.refused else 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Forecast job: local rehearsal, uncounted.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("freeze")
    sub.add_parser("init")
    r = sub.add_parser("run")
    r.add_argument("--no-download", action="store_true")
    args = ap.parse_args(argv)
    if args.cmd == "freeze":
        return cmd_freeze()
    if args.cmd == "init":
        return cmd_init()
    return cmd_run(download=not args.no_download)


if __name__ == "__main__":
    raise SystemExit(main())
