"""Read-only look at the official forecast ledger, for the owner:

    uv run python -m scripts.ledger_check                 # today's session (New York)
    uv run python -m scripts.ledger_check --day 2026-12-24

Prints chain status, number of entries, and for the day: forecaster names, accepted,
missed, rejected with the reason. Never forecast values, scores, market values or
secrets. It creates and changes nothing. Uses your own gcloud login (needs read access to
the ledger and audit buckets). Exit 0 = chains fine, 1 = something is broken.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import date
from typing import Final

from kestrel_core.audit import AuditEntry, verify_entries
from kestrel_core.clock import Clock, SystemClock
from kestrel_core.market_calendar import MarketCalendar
from kestrel_gcp.audit_gcs import GcsAuditLog, GcsObjectStore
from kestrel_validation.chain_store import AppendOnlyAnchor
from kestrel_validation.forecast_ledger import forecast_store
from kestrel_validation.forecast_repair import inspect_ledger
from kestrel_validation.stores import load_store_config

CLOCK: Clock = SystemClock()
HEADS: Final = "heads/forecasts/"  # as in scripts/forecast_govern.py (a test compares them)


def _out(line: str) -> None:
    sys.stdout.write(line + "\n")


def _why(outcome: str) -> str:
    """The reason without the part that may quote a number computed from prices."""
    return outcome.split("cannot forecast", maxsplit=1)[0].strip()


def _ledger_lines(led: GcsObjectStore, day: str, audit: Sequence[AuditEntry]) -> bool:
    store = forecast_store(led)
    s = inspect_ledger(store, AppendOnlyAnchor(led, HEADS))
    ok = s.status == "ok"
    # Status only: the detail of a broken entry may quote its content.
    _out(f"LEDGER CHAIN {'OK' if ok else 'BROKEN: ' + s.status}: {s.entries} entries, "
         f"checkpoint at {s.checkpoint}")  # fmt: skip
    if not ok:
        return False
    noted = {(a.inputs.get("seq"), a.inputs.get("hash")) for a in audit
             if a.action == "forecast_ledger.batch" and a.outcome == "recorded"}  # fmt: skip
    for e in store.entries():
        if e.kind == "batch" and e.body["data_session"] == day:
            _out(f"ACCEPTED {e.body['forecaster_id']}: entry {e.seq}, session {day}, for "
                 f"{e.body['target_session']}, at {e.timestamp:%H:%M:%S}Z, in audit log: "
                 f"{'yes' if (e.seq, e.hash) in noted else 'NO'}")  # fmt: skip
        if e.kind == "missed":
            versions = e.body["versions"]
            n = len(versions) if isinstance(versions, list) else 0
            _out(f"MISSED session {e.body['data_session']}: {n} forecasters, "
                 f"reason {e.body['reason']}")  # fmt: skip
    return True


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only check of the forecast ledger.")
    ap.add_argument("--day", type=date.fromisoformat, default=None, help="session, YYYY-MM-DD")
    day = ap.parse_args(argv).day or MarketCalendar.exchange_date(CLOCK.now())
    cfg = load_store_config()
    if cfg.project is None:
        raise SystemExit("no project in config/governance/stores.json")
    audit: Sequence[AuditEntry] = ()
    audit_ok = True
    try:
        objects = GcsObjectStore.connect(cfg.project, cfg.bucket("audit"))
        audit = GcsAuditLog(objects, CLOCK, prefix="governance/").entries()
        verify_entries(audit)
        _out(f"AUDIT CHAIN OK: {len(audit)} entries")
    except Exception as exc:  # noqa: BLE001 - the ledger is still worth checking
        audit_ok = False
        _out(f"AUDIT CHAIN NOT VERIFIED: {type(exc).__name__}")
    led = GcsObjectStore.connect(cfg.project, cfg.bucket("ledger"))
    ledger_ok = _ledger_lines(led, day.isoformat(), audit)
    bad = [a for a in audit if a.action in ("forecast_ledger.batch", "forecast_ledger.parse")
           and a.outcome.startswith("refused")]  # fmt: skip
    for a in bad:
        _out(f"REJECTED at {a.timestamp:%Y-%m-%d %H:%M:%S}Z: {_why(a.outcome)}")
    _out(f"rejected, all days: {len(bad)}" if audit_ok else "rejected: unknown")
    return 0 if ledger_ok and audit_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
