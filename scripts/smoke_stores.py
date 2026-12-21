"""Smoke test of the Phase 3C stores against the REAL project. YOU run this, after
`terraform apply`, with your Application Default Credentials:

    export KESTREL_MODE=paper KESTREL_GCP_PROJECT_ID=<project>
    export KESTREL_AUDIT_LOG_BUCKET=<project>-kestrel-audit-log
    uv run python scripts/smoke_stores.py

What it touches (nothing else; no Alpaca, no orders):
* control DB: kill_switches/smoke-<id> (set, read, deleted) and
  approval_decisions/smoke-<id> (deleted). Real kill switches are only READ.
* runtime DB: budgets/smoke-agent__* and approval_requests/smoke-<id> (deleted).
* audit bucket: 3 objects under smoke/<id>/ (they stay until retention allows
  deletion; a few hundred bytes).
Real concurrency is exercised (threads racing on one budget doc and one approval).
Exit code 0 only if every check passes.
"""

from __future__ import annotations

import sys
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from kestrel_core.approvals import ConsumeOutcome, DecisionRecord, RequestRecord
from kestrel_core.budgets import BudgetKind
from kestrel_core.clock import SystemClock
from kestrel_core.config import load_settings
from kestrel_core.kill_switch import GLOBAL_SCOPE, KillSwitches
from kestrel_gcp.stores import DEFAULT_TEAMS

Check = Callable[[], None]


class SmokeCheckError(Exception):
    pass


def need(cond: object, detail: object = "") -> None:
    """Like assert, but never stripped by ``python -O``."""
    if not cond:
        raise SmokeCheckError(str(detail) if detail else "check failed")


def _threads(n: int, fn: Callable[[int], Any]) -> list[Any]:
    out: list[Any] = [None] * n
    barrier = threading.Barrier(n, timeout=30)

    def run(i: int) -> None:
        barrier.wait()
        try:
            out[i] = fn(i)
        except Exception as exc:  # noqa: BLE001 - reported by the caller
            out[i] = exc

    ts = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(timeout=60)
    return out


def main() -> int:  # noqa: PLR0915 - a linear checklist reads best
    from google.cloud import firestore  # noqa: PLC0415

    from kestrel_core.audit import InMemoryAuditLog  # noqa: PLC0415
    from kestrel_gcp.audit_gcs import GcsAuditLog, GcsObjectStore  # noqa: PLC0415
    from kestrel_gcp.docstore import FirestoreDocStore  # noqa: PLC0415
    from kestrel_gcp.stores import (  # noqa: PLC0415
        FirestoreApprovalStore,
        FirestoreBudgetStore,
        FirestoreKillSwitchStore,
    )

    s = load_settings()  # mode assertion: paper only
    if not (s.gcp_project_id and s.audit_log_bucket):
        sys.stdout.write("set KESTREL_GCP_PROJECT_ID and KESTREL_AUDIT_LOG_BUCKET\n")
        return 2
    project = s.gcp_project_id
    run_id = f"smoke-{uuid.uuid4().hex[:12]}"
    ctl_client = firestore.Client(project=project, database=s.firestore_control_db)
    rt_client = firestore.Client(project=project, database=s.firestore_runtime_db)
    ctl, rt = FirestoreDocStore(ctl_client), FirestoreDocStore(rt_client)
    cleanup: list[Any] = []
    failures: list[str] = []

    def check(name: str, fn: Check) -> None:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - every failure is reported
            failures.append(name)
            sys.stdout.write(f"FAIL {name}: {type(exc).__name__}: {exc}\n")
        else:
            sys.stdout.write(f"ok   {name}\n")

    def kill_switches() -> None:
        store = FirestoreKillSwitchStore(ctl, now=lambda: datetime.now(UTC), actor="smoke")
        ks = KillSwitches(store, InMemoryAuditLog(SystemClock()))
        for scope in (GLOBAL_SCOPE, *DEFAULT_TEAMS):
            v = store.get(scope)
            sys.stdout.write(f"     {scope}: {'running' if v is False else 'HALTED/unknown'}\n")
        cleanup.append(ctl_client.document(f"kill_switches/{run_id}"))
        need(store.get(run_id) is None)
        store.set(run_id, True)
        need(store.get(run_id) is True)
        need(ks.is_halted(run_id))
        missing = f"{run_id}-missing"
        need(store.get(missing) is None)  # missing doc reads as unknown -> halted

    def budgets() -> None:
        store = FirestoreBudgetStore(rt)
        key = ("smoke-agent", date.today(), BudgetKind.TOOL_CALLS)  # noqa: DTZ011 - doc key only
        cleanup.append(rt_client.document(f"budgets/smoke-agent__{key[1].isoformat()}__tool_calls"))
        results = _threads(10, lambda _: store.try_reserve(key, Decimal(1), Decimal(3)))
        errors = [r for r in results if isinstance(r, Exception)]
        need(not errors, errors)
        need(results.count(True) == 3, results)
        need(store.usage(key) == (Decimal(0), Decimal(3)))
        store.settle(key, Decimal(1), Decimal(1))
        store.release(key, Decimal(2))
        need(store.usage(key) == (Decimal(1), Decimal(0)))

    def approvals() -> None:
        store = FirestoreApprovalStore(rt, ctl)
        now = datetime.now(UTC)
        rec = RequestRecord(
            id=run_id,
            requested_by="smoke-agent",
            action="smoke",
            payload={},
            reason="smoke test",
            created_at=now,
            expires_at=now + timedelta(minutes=10),
        )
        cleanup.append(rt_client.document(f"approval_requests/{run_id}"))
        cleanup.append(ctl_client.document(f"approval_decisions/{run_id}"))
        store.create_request(rec)
        need(len([r for r in store.unconsumed_requests() if r.id == run_id]) == 1)
        d = DecisionRecord(id=run_id, approve=True, decided_by="smoke-owner", decided_at=now)
        need(store.create_decision(d))
        need(not store.create_decision(d))  # create-only
        results = _threads(
            5, lambda i: store.consume(run_id, agent_id="smoke-agent", run_id=f"r{i}", now=now)
        )
        need(results.count(ConsumeOutcome.CONSUMED) == 1, results)
        need(results.count(ConsumeOutcome.ALREADY_CONSUMED) == 4, results)

    def audit() -> None:
        bucket = s.audit_log_bucket
        if bucket is None:
            raise SmokeCheckError("KESTREL_AUDIT_LOG_BUCKET not set")
        objs = GcsObjectStore.connect(project, bucket)
        log = GcsAuditLog(objs, SystemClock(), prefix=f"smoke/{run_id}/")
        for i in range(3):
            log.append(actor="smoke", action="smoke.append", inputs={"i": i}, outcome="ok")
        again = GcsAuditLog(objs, SystemClock(), prefix=f"smoke/{run_id}/")
        need(again.head_hash() == log.head_hash())
        again.verify_chain(expected_head=log.head_hash())
        need(not objs.create(f"smoke/{run_id}/000000000001.json", b"{}"))  # no overwrite

    check("kill switches (control DB)", kill_switches)
    check("budgets: 10 racing reserves, cap 3 (runtime DB)", budgets)
    check("approvals: decision create-only, 5 racing consumes (both DBs)", approvals)
    check("audit: append, rediscover head, verify, no overwrite (GCS)", audit)

    for ref in cleanup:
        try:
            ref.delete()
        except Exception as exc:  # noqa: BLE001 - reported, not fatal
            sys.stdout.write(f"cleanup failed for {ref.path}: {type(exc).__name__}\n")
    sys.stdout.write("ALL OK\n" if not failures else f"FAILED: {failures}\n")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
