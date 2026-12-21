"""Halt or resume a kill switch without a deploy. YOU run this.

    export KESTREL_MODE=paper KESTREL_GCP_PROJECT_ID=<project>
    export KESTREL_AUDIT_LOG_BUCKET=<project>-kestrel-audit-log
    uv run python scripts/kill_switch.py status
    uv run python scripts/kill_switch.py halt --scope global --reason "..."
    uv run python scripts/kill_switch.py resume --scope trading --reason "..." --yes

``status`` prints the fail-closed reading: a missing or malformed doc shows HALTED.
``halt`` always sets the flag first; an audit failure afterwards is reported (and
written to the local fallback log) but cannot undo the halt. ``resume`` needs the
audit bucket and --yes. Uses your Application Default Credentials: no service
account can write the control database, so only you can resume.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from kestrel_core.audit import AuditLog
from kestrel_core.audit_fallback import FallbackAuditLog
from kestrel_core.clock import SystemClock
from kestrel_core.config import load_settings
from kestrel_core.errors import AuditUnavailable
from kestrel_core.kill_switch import GLOBAL_SCOPE, KillSwitches, KillSwitchStore
from kestrel_gcp.stores import DEFAULT_TEAMS

FALLBACK: Final = Path("audit-fallback.jsonl")


def reading(store: KillSwitchStore, scope: str) -> str:
    try:
        v = store.get(scope)
    except Exception as exc:  # noqa: BLE001 - shown, and read as halted
        return f"HALTED (read failed: {type(exc).__name__})"
    if v is False:
        return "running"
    return "HALTED" if v is True else "HALTED (missing or malformed doc)"


def run(  # noqa: PLR0913 - explicit CLI wiring
    store: KillSwitchStore,
    audit: AuditLog | None,
    cmd: str,
    scope: str | None,
    *,
    reason: str,
    yes: bool,
    out: Callable[[str], object],
) -> int:
    if cmd == "status":
        for s in (GLOBAL_SCOPE, *DEFAULT_TEAMS):
            out(f"{s}: {reading(store, s)}")
        return 0
    if scope is None or not reason.strip():
        out("--scope and --reason are required")
        return 2
    if cmd == "resume" and (not yes or audit is None):
        out("resume needs --yes and KESTREL_AUDIT_LOG_BUCKET (every un-halt is audited)")
        return 2
    if audit is None:  # halt without an audit sink: still halt, then say so loudly
        store.set(scope, True)
        out(f"{scope}: {reading(store, scope)}  (NOT AUDITED: no audit bucket configured)")
        return 1
    ks = KillSwitches(store, audit)
    try:
        if cmd == "halt":
            ks.halt(scope, actor="owner", reason=reason)
        else:
            ks.resume(scope, actor="owner", reason=reason)
    except AuditUnavailable:
        out(f"{scope}: {reading(store, scope)}  (AUDIT FAILED: see {FALLBACK} and stderr)")
        return 1
    out(f"{scope}: {reading(store, scope)}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Halt or resume a kill switch.")
    ap.add_argument("cmd", choices=["status", "halt", "resume"])
    ap.add_argument("--scope")
    ap.add_argument("--reason", default="")
    ap.add_argument("--yes", action="store_true")
    args = ap.parse_args(argv)
    settings = load_settings()  # mode assertion: paper only
    if not settings.gcp_project_id:
        sys.stdout.write("set KESTREL_GCP_PROJECT_ID\n")
        return 2
    from kestrel_gcp.audit_gcs import GcsAuditLog, GcsObjectStore  # noqa: PLC0415
    from kestrel_gcp.docstore import FirestoreDocStore  # noqa: PLC0415
    from kestrel_gcp.stores import FirestoreKillSwitchStore  # noqa: PLC0415

    project = settings.gcp_project_id
    store = FirestoreKillSwitchStore(
        FirestoreDocStore.connect(project, settings.firestore_control_db),
        now=lambda: datetime.now(UTC),
        actor="owner:kill_switch.py",
    )
    audit: AuditLog | None = None
    if settings.audit_log_bucket:
        sink = GcsAuditLog(
            GcsObjectStore.connect(project, settings.audit_log_bucket), SystemClock()
        )
        audit = FallbackAuditLog(sink, FALLBACK)
    return run(
        store,
        audit,
        args.cmd,
        args.scope,
        reason=args.reason,
        yes=args.yes,
        out=lambda s: sys.stdout.write(s + "\n"),
    )


if __name__ == "__main__":
    raise SystemExit(main())
