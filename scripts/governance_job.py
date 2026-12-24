"""The ONE governance entry point (Phase 4E, owner). Runs only as kst-governance.

    export KESTREL_MODE=paper
    uv run python scripts/governance_job.py drain [--max 200]
    uv run python scripts/governance_job.py evaluate --seq N --hash H
    uv run python scripts/governance_job.py copy-heads [--apply]   # one-time, F03
    python -m scripts.governance_job forecast-govern    # Cloud Run; also forecast-init,
                                                        # forecast-verify, forecast-repair

Before anything else it checks, with Google's tokeninfo, that its credentials act
as the governance service account in config/governance/stores.json (impersonated
locally, ambient in Cloud Run); any other identity is refused (exit 2). Every
bucket client is checked again per role (kst-promotion for the holdout, granted
just in time: RUNBOOK).

drain     decide queued research submissions (kestrel_validation.submissions):
          governance runs each requested trial and robustness suite itself.
          Exit 1 if it stopped on an undecided message (left queued).
evaluate  run the promotion gates on one recorded candidate trial and append its
          GateRecord (promotion.evaluate_candidate). Exit 0 whatever the verdict;
          the verdict is printed and recorded.
copy-heads  copy the pre-F03 head checkpoints to create-only objects (scripts/copy_heads.py).
          Dry run unless --apply; exit 1 = refused, nothing copied.
forecast-*  the official forecast ledger (scripts/forecast_govern.py, Phase 5A.2b).
          Cloud Run only: never impersonates, whatever stores.json says. This file
          opens the ledger bucket and audit log for it; it gets no other store, and
          the trial, gate and holdout wiring is not installed.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

if not __package__:  # run as a file: make the repo root importable, as -m does
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import copy_heads, forecast_cloud, forecast_govern

from kestrel_core.audit import AuditLog
from kestrel_core.clock import SystemClock
from kestrel_core.config import load_settings
from kestrel_core.redaction import install_output_filter
from kestrel_gcp.audit_gcs import GcsAuditLog
from kestrel_gcp.governance import GcpGovernanceCloud
from kestrel_gcp.identity import IdentityError, assert_identity, credentials_for
from kestrel_gcp.identity import subscriber_client as _subscriber
from kestrel_gcp.submissions_pubsub import drain
from kestrel_validation import stores
from kestrel_validation.chain_store import Objects
from kestrel_validation.gates import GATES_HEADS, EvaluationBody, gate_hashes
from kestrel_validation.promotion import evaluate_candidate
from kestrel_validation.submissions import Outcome, drain_one
from kestrel_validation.trials import (
    TRIALS_HEADS,
    governance_registry,
    load_trial_cap,
    trial_hashes,
)

ACTOR = "governance-job"


def _as_governance(cfg: stores.StoreConfig) -> str | None:
    """None if the job may run, else why not."""
    want = cfg.identity("governance")
    try:
        assert_identity(credentials_for(want if cfg.impersonate else None), want)
    except IdentityError as exc:
        return str(exc)
    except Exception as exc:  # noqa: BLE001 - no usable credentials: refuse
        return f"cannot establish identity ({type(exc).__name__})"
    return None


def _drain(cfg: stores.StoreConfig, max_messages: int) -> int:
    cap, problem = load_trial_cap()
    if cap is None:  # review: an operator problem must not become final refusals
        sys.stdout.write(f"REFUSED to drain: {problem}\n")
        return 2
    registry = governance_registry()
    registry.verify()  # fail closed before deciding anything
    markers = stores.gcs_objects(cfg, cfg.bucket("ledger"), "governance")
    clock = SystemClock()
    sub = _subscriber(cfg.identity("governance") if cfg.impersonate else None)
    path = sub.subscription_path(cfg.project, cfg.submissions_subscription)

    def decide(raw: bytes) -> tuple[Outcome, str]:
        return drain_one(raw, registry=registry, markers=markers, now=clock.now())

    report = drain(sub, path, decide, max_messages=max_messages)
    sys.stdout.write(
        f"decided: {report.decided or 'none'}; deferred (retried later): {report.deferred}\n"
    )
    if report.stopped:
        sys.stdout.write(f"STOPPED (message left queued): {report.stopped}\n")
        return 1
    return 0


def _evaluate(seq: int, entry_hash: str) -> int:
    g = evaluate_candidate(actor=ACTOR, trial_seq=seq, trial_hash=entry_hash)
    ev = EvaluationBody.model_validate(g.body)
    sys.stdout.write(f"gate record seq {g.seq}: {ev.status.value}\n")
    for r in ev.in_sample:
        sys.stdout.write(f"  {r.name:<28} {r.status.value:<18} {r.detail[:120]}\n")
    return 0


def _copy_heads(cfg: stores.StoreConfig, apply: bool) -> int:
    log = stores.gcs_objects(cfg, cfg.bucket("audit"), "governance")
    clock = SystemClock()
    return copy_heads.copy_heads(
        ledgers={
            "trials": copy_heads.Ledger(trial_hashes(cfg), copy_heads.OLD_TRIALS, TRIALS_HEADS),
            "gates": copy_heads.Ledger(gate_hashes(cfg), copy_heads.OLD_GATES, GATES_HEADS),
        },
        chains={p: GcsAuditLog(log, clock, prefix=p) for p in ("entries/", "governance/")},
        old=stores.gcs_objects(cfg, cfg.bucket("head"), "governance"),
        new=stores.gcs_objects(cfg, cfg.bucket("ledger"), "governance"),
        audit=stores.gcs_audit(cfg),
        now=clock.now,
        apply=apply,
        out=lambda m: sys.stdout.write(m + "\n"),
    )


def _forecast_stores(cfg: stores.StoreConfig) -> tuple[Objects, AuditLog]:
    """All the forecast commands get: the governance-ledger bucket and the audit log."""
    cloud = GcpGovernanceCloud()
    return cloud.objects(cfg, cfg.bucket("ledger"), "governance"), cloud.audit_log(cfg)


def _forecast(args: argparse.Namespace, cfg: stores.StoreConfig) -> int:
    cfg = cfg.model_copy(update={"impersonate": False})
    why = _as_governance(cfg)
    if why is not None:
        forecast_cloud.alert("job_failed", f"{args.cmd}: not running as governance: {why}")
        return 2
    return forecast_govern.run(args, lambda: _forecast_stores(cfg))


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Governance job (runs only as kst-governance).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("drain")
    d.add_argument("--max", type=int, default=200)
    e = sub.add_parser("evaluate")
    e.add_argument("--seq", type=int, required=True)
    e.add_argument("--hash", required=True)
    h = sub.add_parser("copy-heads")
    h.add_argument("--apply", action="store_true")
    forecast_govern.add_commands(sub)
    args = ap.parse_args(argv)
    load_settings()  # mode assertion (paper) before anything else
    cfg = stores.load_store_config()
    if cfg.backend != "gcs" or not (cfg.project and cfg.submissions_subscription):
        sys.stdout.write("config/governance/stores.json must be the gcs backend\n")
        return 2
    if args.cmd in forecast_govern.COMMANDS:
        return _forecast(args, cfg)
    why = _as_governance(cfg)
    if why is not None:
        sys.stdout.write(f"REFUSED: not running as the governance service account: {why}\n")
        return 2
    stores.install_cloud(GcpGovernanceCloud())
    if args.cmd == "drain":
        return _drain(cfg, args.max)
    if args.cmd == "copy-heads":
        return _copy_heads(cfg, args.apply)
    return _evaluate(args.seq, args.hash)


if __name__ == "__main__":
    install_output_filter()
    raise SystemExit(main())
