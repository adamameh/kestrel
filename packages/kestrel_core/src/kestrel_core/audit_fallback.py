"""Never fail silently when the audit sink is down.

``FallbackAuditLog`` wraps any sink. If ``append`` fails it writes a minimal record
(time, actor, action, run_id, outcome, error type; never inputs, never the error
message, which could carry data) to a local JSONL fallback file AND to stderr, then
raises ``AuditUnavailable`` so the caller fails closed.

Callers that must not be blocked by an audit outage (flatten and risk-reducing
orders, see ``KillSwitches.guard``) suppress that exception; the fallback record
still exists.
"""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import TextIO

from pydantic import JsonValue

from kestrel_core.audit import AuditEntry, AuditLog
from kestrel_core.errors import AuditUnavailable

__all__ = ["FallbackAuditLog"]


class FallbackAuditLog:
    def __init__(self, inner: AuditLog, fallback_path: Path, stream: TextIO | None = None) -> None:
        self._inner = inner
        self._path = fallback_path
        self._stream = stream
        self._lock = threading.Lock()

    def append(
        self,
        *,
        actor: str,
        action: str,
        inputs: Mapping[str, JsonValue],
        outcome: str,
        cost_usd: Decimal = Decimal(0),
    ) -> AuditEntry:
        try:
            return self._inner.append(
                actor=actor, action=action, inputs=inputs, outcome=outcome, cost_usd=cost_usd
            )
        except Exception as exc:
            run_id = inputs.get("run_id")
            self._record(
                {
                    "ts": datetime.now(UTC).isoformat(),
                    "event": "audit_append_failed",
                    "actor": actor[:128],
                    "action": action[:128],
                    "run_id": run_id[:128] if isinstance(run_id, str) else None,
                    "outcome": outcome[:256],
                    "error_type": type(exc).__name__,
                }
            )
            raise AuditUnavailable(f"audit append failed: {type(exc).__name__}") from exc

    def _record(self, rec: dict[str, str | None]) -> None:
        line = json.dumps(rec, sort_keys=True)
        stream = self._stream if self._stream is not None else sys.stderr
        with self._lock:
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                with self._path.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError as file_exc:
                stream.write(f"AUDIT FALLBACK FILE FAILED: {type(file_exc).__name__}\n")
            stream.write(f"AUDIT SINK FAILURE: {line}\n")
            stream.flush()

    def entries(self, since_seq: int = 0) -> Sequence[AuditEntry]:
        return self._inner.entries(since_seq)

    def head_hash(self) -> str:
        return self._inner.head_hash()

    def verify_chain(self, expected_head: str | None = None) -> None:
        self._inner.verify_chain(expected_head)
