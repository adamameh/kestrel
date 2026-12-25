"""Official forecast jobs on Cloud Run (Phase 5A.2b). One command per job and account.

    python -m scripts.forecast_cloud ingest      # kst-svc-ingest: snapshot after the close
    python -m scripts.forecast_cloud forecast    # kst-forecaster: publish forecasts
    python -m scripts.forecast_cloud digest      # kst-svc-alerts: post the scoreboard to Slack

The fourth job, governance, is not here: ``scripts/governance_job.py`` is the only
governance entry point (``forecast-govern``). Nothing here can open the ledger.

``forecast --no-publish`` prints instead of publishing. ``digest --dry-run-post`` posts
one message labelled DRY RUN for the owner to approve.

``check-access --job NAME`` proves what that job's account can and cannot do.

Every command first checks that it runs as its own service account, with ambient
credentials only: this file never impersonates anyone. No orders, no LLM. A line with
``kestrel_alert`` in the log emails the owner; exit 1 marks the execution as failed.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from collections.abc import Callable, Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Final

from google.cloud import storage  # type: ignore[attr-defined]  # no py.typed
from pydantic import BaseModel, ConfigDict, Field
from scripts import forecast_access

from kestrel_alerts.slack import AlertSink, SlackWebhookSink, load_webhook_url
from kestrel_core.audit import InMemoryAuditLog
from kestrel_core.clock import Clock, SystemClock
from kestrel_core.config import load_settings
from kestrel_core.kill_switch import KillSwitches
from kestrel_core.market_calendar import MarketCalendar
from kestrel_core.redaction import install_output_filter, scrub, scrub_json
from kestrel_gcp.audit_gcs import GcsObjectStore
from kestrel_gcp.docstore import FirestoreDocStore
from kestrel_gcp.identity import (
    assert_identity,
    credentials_for,
    publisher_client,
)
from kestrel_gcp.stores import FirestoreKillSwitchStore
from kestrel_gcp.submissions_pubsub import publish_bytes
from kestrel_ingest.alpaca_calendar import AlpacaCalendarSource, fetch_sessions
from kestrel_ingest.alpaca_calendar import snapshot_from_sessions as calendar_snapshot
from kestrel_ingest.alpaca_http import ReadOnlyAlpacaClient
from kestrel_ingest.credentials import load_data_credentials
from kestrel_ingest.downloader import run_download
from kestrel_lake.forward import FORWARD_ROOT, load_forward_policy
from kestrel_lake.schemas import FORWARD_FEED
from kestrel_lake.snapshot import (
    SnapshotObjects,
    fetch_snapshot,
    has_calendar,
    latest_manifest,
    publish_calendar,
    publish_snapshot,
    read_manifest,
)
from kestrel_validation import forecast_settings
from kestrel_validation.forecast_cloud import (
    forecast_pass,
    scoreboard_name,
)
from kestrel_validation.forecast_daily import data_ready_at
from kestrel_validation.forecast_data import ForwardInputs
from kestrel_validation.forecast_freeze import load_forecasters
from kestrel_validation.forecast_ledger import load_alpha_plan
from kestrel_validation.ladder import SYMBOLS
from kestrel_validation.submissions import Outcome

REPO: Final = Path(__file__).resolve().parents[1]
CONFIG: Path = REPO / "config"
MAX_REQUESTS: Final = 200  # a full year of one-minute bars is about 45 requests
CALENDAR_AHEAD: Final = timedelta(days=120)  # governance works on it through an outage
CLOCK: Clock = SystemClock()


class CloudConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    project: str
    forward_bucket: str
    forecast_topic: str
    forecast_subscription: str
    ingest_sa: str
    forecaster_sa: str
    alerts_sa: str


class _BadSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    session: date
    reason: str = Field(min_length=1)
    approved_by: str = Field(min_length=1)
    approved_on: date


class _BadSnapshots(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    rule: str
    snapshots: tuple[_BadSnapshot, ...]


def bad_snapshots() -> frozenset[date]:
    """Sessions whose sealed snapshot the owner declared bad. No default: a missing or
    invalid file fails the job."""
    raw = (CONFIG / "governance" / "bad_snapshots.json").read_text()
    return frozenset(x.session for x in _BadSnapshots.model_validate_json(raw).snapshots)


def load_config() -> CloudConfig:
    return CloudConfig.model_validate_json((CONFIG / "forecast_cloud.json").read_text())


def _log(line: dict[str, Any]) -> None:
    """The only way out for a job's own lines. Scrubbed here as well as by the output
    filter, so it holds wherever the function is called from."""
    sys.stdout.write(json.dumps(scrub_json(line), sort_keys=True) + "\n")


def alert(kind: str, message: str) -> None:
    """One structured line; a log-based alert policy emails the owner about it."""
    _log({"severity": "ERROR", "kestrel_alert": kind, "message": scrub(message)[:500]})


def info(event: str, message: str) -> None:
    _log({"severity": "INFO", "kestrel_event": event, "message": scrub(message)[:2000]})


def warn(event: str, message: str) -> None:
    _log({"severity": "WARNING", "kestrel_event": event, "message": scrub(message)[:500]})


# ------------------------------------------------------------------ cloud wiring (faked in tests)
def _assert_runs_as(email: str) -> None:
    assert_identity(credentials_for(None), email)


def forward_objects(cfg: CloudConfig) -> SnapshotObjects:
    client = storage.Client(project=cfg.project, credentials=credentials_for(None))
    return GcsObjectStore(client.bucket(cfg.forward_bucket))


def switches(cfg: CloudConfig) -> KillSwitches:
    docs = FirestoreDocStore.connect(cfg.project, load_settings().firestore_control_db)
    # Read-only use: is_halted writes no audit entry, and no job can set a switch.
    return KillSwitches(FirestoreKillSwitchStore(docs), InMemoryAuditLog(CLOCK))


def _client(project: str) -> ReadOnlyAlpacaClient:
    return ReadOnlyAlpacaClient(load_data_credentials(project), max_requests=MAX_REQUESTS)


def _publish(cfg: CloudConfig) -> Callable[[bytes], tuple[Outcome, str]]:
    pub = publisher_client(None)
    path = pub.topic_path(cfg.project, cfg.forecast_topic)

    def send(raw: bytes) -> tuple[Outcome, str]:
        return Outcome.RECORDED, publish_bytes(pub, path, raw)  # accepted by the queue only

    return send


def _slack(cfg: CloudConfig) -> AlertSink:
    return SlackWebhookSink(load_webhook_url(cfg.project))


def new_settings_hash() -> str | None:
    """What a new forecast must carry; None while only the old format is written (B1). A
    mismatch raises, so the job stops before it does anything."""
    if not forecast_settings.WRITE_NEW_FORMAT:
        return None
    return forecast_settings.check_settings(
        CONFIG, forward_start=load_forward_policy().forward_start)  # fmt: skip


# ------------------------------------------------------------------ jobs
def cmd_ingest(cfg: CloudConfig) -> int:
    _assert_runs_as(cfg.ingest_sa)
    new_settings_hash()
    objects, first = forward_objects(cfg), load_forward_policy().forward_start
    now = CLOCK.now()
    today = MarketCalendar.exchange_date(now)
    if today < first or read_manifest(objects, today) is not None:
        return 0
    with _client(cfg.project) as client:
        ahead = today + CALENDAR_AHEAD
        if not has_calendar(objects, today):
            # Also on closed days and under a halt: only a calendar fetched on the day can
            # tell a missed session from a day the exchange did not open.
            asked = CLOCK.now()  # before asking: it proves nothing about a later day
            specs = fetch_sessions(client, first, ahead)
            publish_calendar(objects, calendar_snapshot(first, ahead, specs), asked)
        if switches(cfg).is_halted():
            info("ingest", "global halt: no market data pulled")
            return 0
        s = MarketCalendar(AlpacaCalendarSource(client)).session_on(today)
        if s is None or now < data_ready_at(s):
            return 0
        # Start from the last snapshot, so earlier rows are kept and merged, never lost.
        before = latest_manifest(objects, today, skip=bad_snapshots())
        if before is not None:
            fetch_snapshot(objects, before, FORWARD_ROOT)
        run_download(client, FORWARD_ROOT, symbols=list(SYMBOLS), start=first, end=today,
                     feed=FORWARD_FEED, now=CLOCK.now)  # fmt: skip
        cal = calendar_snapshot(first, ahead, fetch_sessions(client, first, ahead))
    data = ForwardInputs(FORWARD_ROOT)
    faults = {x: f for x in SYMBOLS if (f := data.fault(x, today)) is not None}
    lock = s.close_utc + timedelta(minutes=load_alpha_plan().lock_minutes)
    if faults and CLOCK.now() <= lock:
        alert("bad_data", f"{today} not sealed, will retry until the lock: {faults}")
        return 1
    m = publish_snapshot(objects, FORWARD_ROOT, today, cal, CLOCK.now(),
                         name_feed=forecast_settings.WRITE_NEW_FORMAT)  # fmt: skip
    info("ingest", f"snapshot {m.session} {m.attempt}: {len(m.files)} files")
    if faults:
        alert("bad_data", f"{today} sealed after the lock with faults, nobody can forecast "
                          f"from it: {faults}")  # fmt: skip
        return 1
    return 0


def cmd_forecast(cfg: CloudConfig, *, publish: bool) -> int:
    _assert_runs_as(cfg.forecaster_sa)
    settings_hash = new_settings_hash()

    def show(raw: bytes) -> tuple[Outcome, str]:
        info("not_published", raw.decode())
        return Outcome.RECORDED, "not published"

    with tempfile.TemporaryDirectory() as tmp:
        rep = forecast_pass(
            objects=forward_objects(cfg), frozen=load_forecasters(CONFIG),
            switches=switches(cfg), send=_publish(cfg) if publish else show, clock=CLOCK.now,
            lock_minutes=load_alpha_plan().lock_minutes, workdir=Path(tmp),
            settings_hash=settings_hash,
        )  # fmt: skip
    if rep.session is not None:
        info("forecast", f"{rep.session}: sent {rep.issued}; waiting {rep.waiting}")
    bad = {**rep.refused, **({"all": rep.problem} if rep.problem else {})}
    if bad:
        alert("forecast_failed", f"{rep.session}: {bad}")
    return 1 if bad else 0


def cmd_digest(cfg: CloudConfig, *, dry_run_post: bool) -> int:
    _assert_runs_as(cfg.alerts_sa)
    if switches(cfg).is_halted():
        info("digest", "global halt: nothing posted")
        return 0
    objects = forward_objects(cfg)
    today = MarketCalendar.exchange_date(CLOCK.now())
    sent = f"digest_sent/{today.isoformat()}.json"
    if dry_run_post:
        m = latest_manifest(objects, today)
        day = today if m is None else m.session
    else:
        day = today
    raw = objects.read(scoreboard_name(day))
    if raw is None:
        if dry_run_post:
            info("digest", f"no scoreboard for {day} yet: nothing posted")
        return 2 if dry_run_post else 0
    board = json.loads(raw)
    if board.get("scores") != "hidden":  # written by an image that still showed them
        info("digest", f"the scoreboard for {day} may show running scores: not posted")
        return 2 if dry_run_post else 0
    text = str(board["text"])
    if dry_run_post:
        text = f"*[DRY RUN] approval copy, the daily digest is not live*\n{text}"
    elif not objects.create(sent, json.dumps({"at": CLOCK.now().isoformat()}).encode()):
        return 0  # at most once: marked before sending
    _slack(cfg).send({"text": text})
    info("digest", f"posted {day}{' (dry run)' if dry_run_post else ''}")
    return 0


def cmd_check_access(cfg: CloudConfig, name: str) -> int:
    accounts: dict[str, tuple[forecast_access.Job, str]] = {
        "ingest": ("ingest", cfg.ingest_sa),
        "forecast": ("forecast", cfg.forecaster_sa),
        "digest": ("digest", cfg.alerts_sa),
    }
    job, account = accounts[name]
    _assert_runs_as(account)
    return forecast_access.run(job, access_cloud(cfg), info)


def access_cloud(cfg: CloudConfig) -> forecast_access.Cloud:
    p = cfg.project
    return forecast_access.GcpCloud(p, load_settings().gcp_region, {
        ("bucket", "forward"): cfg.forward_bucket,
        ("bucket", "ledger"): f"{p}-kestrel-governance-ledger",
        ("bucket", "holdout"): f"{p}-kestrel-holdout",
        ("bucket", "head"): f"{p}-kestrel-audit-head",
        ("topic", "forecasts"): cfg.forecast_topic,
        ("topic", "submissions"): "kestrel-trial-submissions",
        ("subscription", "forecasts"): cfg.forecast_subscription,
    })  # fmt: skip


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Official forecast jobs (Cloud Run only).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("ingest")
    sub.add_parser("forecast").add_argument("--no-publish", action="store_true")
    sub.add_parser("digest").add_argument("--dry-run-post", action="store_true")
    access = sub.add_parser("check-access")
    access.add_argument("--job", choices=("ingest", "forecast", "digest"), required=True)
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    load_settings()  # paper mode assertion before anything else
    cfg = load_config()
    jobs: dict[str, Callable[[], int]] = {
        "ingest": lambda: cmd_ingest(cfg),
        "forecast": lambda: cmd_forecast(cfg, publish=not args.no_publish),
        "digest": lambda: cmd_digest(cfg, dry_run_post=args.dry_run_post),
        "check-access": lambda: cmd_check_access(cfg, args.job),
    }
    try:
        return jobs[args.cmd]()
    except Exception as exc:  # noqa: BLE001 - fail closed, and tell the owner
        # Credential and webhook errors name the secret, never its value.
        alert("job_failed", f"{args.cmd}: {type(exc).__name__}: {exc}")
        return 1


if __name__ == "__main__":
    install_output_filter()
    raise SystemExit(main())
