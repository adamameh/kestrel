"""The ONE governance entry point (Phase 4E, owner). Runs only as kst-governance.

    export KESTREL_MODE=paper
    uv run python scripts/governance_job.py drain [--max 200]
    uv run python scripts/governance_job.py evaluate --seq N --hash H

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
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from kestrel_core.clock import SystemClock
from kestrel_core.config import load_settings
from kestrel_gcp.governance import GcpGovernanceCloud
from kestrel_gcp.identity import IdentityError, assert_identity, credentials_for
from kestrel_gcp.identity import subscriber_client as _subscriber
from kestrel_gcp.submissions_pubsub import drain
from kestrel_validation import stores
from kestrel_validation.gates import EvaluationBody
from kestrel_validation.promotion import evaluate_candidate
from kestrel_validation.submissions import Outcome, drain_one
from kestrel_validation.trials import governance_registry, load_trial_cap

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


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Governance job (runs only as kst-governance).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("drain")
    d.add_argument("--max", type=int, default=200)
    e = sub.add_parser("evaluate")
    e.add_argument("--seq", type=int, required=True)
    e.add_argument("--hash", required=True)
    args = ap.parse_args(argv)
    load_settings()  # mode assertion (paper) before anything else
    cfg = stores.load_store_config()
    if cfg.backend != "gcs" or not (cfg.project and cfg.submissions_subscription):
        sys.stdout.write("config/governance/stores.json must be the gcs backend\n")
        return 2
    why = _as_governance(cfg)
    if why is not None:
        sys.stdout.write(f"REFUSED: not running as the governance service account: {why}\n")
        return 2
    stores.install_cloud(GcpGovernanceCloud())
    if args.cmd == "drain":
        return _drain(cfg, args.max)
    return _evaluate(args.seq, args.hash)


if __name__ == "__main__":
    raise SystemExit(main())
