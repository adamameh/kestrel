"""Verify the audit chain and (optionally) write a head checkpoint. YOU run this,
as the governance service account for --write:

    export KESTREL_MODE=paper KESTREL_GCP_PROJECT_ID=<project>
    export KESTREL_AUDIT_LOG_BUCKET=<project>-kestrel-audit-log
    export KESTREL_AUDIT_HEAD_BUCKET=<project>-kestrel-audit-head
    uv run python scripts/audit_checkpoint.py            # verify only (read-only)
    uv run python scripts/audit_checkpoint.py --write    # verify, then record the head

Verification walks the full chain from genesis and checks the last checkpoint's
entry is still present and unchanged. --write is refused if verification fails.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime

from kestrel_core.config import load_settings
from kestrel_core.errors import AuditIntegrityError
from kestrel_gcp.audit_gcs import GcsAuditLog, HeadCheckpointStore, verify_against_checkpoint


def checkpoint(
    log: GcsAuditLog,
    heads: HeadCheckpointStore,
    *,
    write: bool,
    now: datetime,
    out: Callable[[str], object],
) -> int:
    cp = heads.read()
    try:
        seq, head = verify_against_checkpoint(log, cp)
    except AuditIntegrityError as exc:
        out(f"AUDIT INTEGRITY FAILURE: {exc}")
        return 1
    out(
        f"chain ok: {seq} entries, head {head[:12]}...; last checkpoint: {cp.seq if cp else 'none'}"
    )
    if write:
        heads.write(seq, head, now)
        out(f"checkpoint written at seq {seq}")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify the audit chain; optionally checkpoint.")
    ap.add_argument("--write", action="store_true")
    ap.add_argument("--prefix", default="entries/")
    args = ap.parse_args(argv)
    s = load_settings()
    if not (s.gcp_project_id and s.audit_log_bucket and s.audit_head_bucket):
        sys.stdout.write(
            "set KESTREL_GCP_PROJECT_ID, KESTREL_AUDIT_LOG_BUCKET, KESTREL_AUDIT_HEAD_BUCKET\n"
        )
        return 2
    from kestrel_core.clock import SystemClock  # noqa: PLC0415
    from kestrel_gcp.audit_gcs import GcsObjectStore  # noqa: PLC0415

    log = GcsAuditLog(
        GcsObjectStore.connect(s.gcp_project_id, s.audit_log_bucket),
        SystemClock(),
        prefix=args.prefix,
    )
    heads = HeadCheckpointStore(GcsObjectStore.connect(s.gcp_project_id, s.audit_head_bucket))
    return checkpoint(
        log,
        heads,
        write=args.write,
        now=datetime.now(UTC),
        out=lambda m: sys.stdout.write(m + "\n"),
    )


if __name__ == "__main__":
    raise SystemExit(main())
