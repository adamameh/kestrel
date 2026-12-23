"""Non-blocking alert delivery. Alerts must never block or delay order handling.

``submit`` only does a ``put_nowait`` on a bounded queue and never raises. A single
worker thread formats, sends (with a hard timeout and limited retries) and records
the outcome. Every failure goes to the audit log and to stderr; if the audit log is
itself down, stderr still gets the line. When the queue is full the alert is dropped,
only counted on the caller's thread; the worker later writes the drop count to
stderr and the audit log, so the caller never does any I/O.

Nothing here is ever read back by the order path.
"""

from __future__ import annotations

import contextlib
import queue
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Any, Final, TextIO

from kestrel_alerts.formatting import slack_payload
from kestrel_alerts.schema import TradeAlert
from kestrel_alerts.slack import AlertSink, DeliveryError
from kestrel_core.audit import AuditLog
from kestrel_core.redaction import scrub

__all__ = ["ACTOR", "AlertDispatcher", "Deliverable", "alert_deliverable"]

ACTOR: Final = "alert-dispatcher"
_STOP: Final = object()
_MAX_SENT: Final = 10_000


class Deliverable:
    """What the dispatcher sends: a payload plus safe identifying fields for audit."""

    __slots__ = ("key", "kind", "meta", "payload")

    def __init__(
        self, *, kind: str, key: str, payload: Mapping[str, Any], meta: Mapping[str, str]
    ) -> None:
        self.kind = kind
        self.key = key
        self.payload = payload
        self.meta = dict(meta)


class AlertDispatcher:
    def __init__(  # noqa: PLR0913 - keyword-only knobs, injectable for tests
        self,
        sink: AlertSink,
        audit: AuditLog,
        *,
        maxsize: int = 256,
        attempts: int = 2,
        backoff_s: float = 1.0,
        stderr: TextIO | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if maxsize < 1 or attempts < 1:
            raise ValueError("maxsize and attempts must be >= 1")
        self._sink = sink
        self._audit = audit
        self._attempts = attempts
        self._backoff = backoff_s
        self._stderr = stderr
        self._sleep = sleep
        self._q: queue.Queue[object] = queue.Queue(maxsize=maxsize)
        self._dropped = 0
        self._dropped_reported = 0
        self._lock = threading.Lock()
        self._sent: OrderedDict[str, None] = OrderedDict()  # bounded LRU of sent keys
        self._worker = threading.Thread(target=self._run, name="alert-dispatcher", daemon=True)
        self._worker.start()

    # ----------------------------------------------------------- caller side
    def submit(self, item: Deliverable) -> bool:
        """Queue for delivery. Never blocks, never raises. False if dropped."""
        try:
            self._q.put_nowait(item)
        except queue.Full:
            with self._lock:  # counter only: no I/O on the caller's thread
                self._dropped += 1
            return False
        except Exception:  # noqa: BLE001 - submit must never raise into the order path
            return False
        return True

    @property
    def dropped(self) -> int:
        with self._lock:
            return self._dropped

    def close(self, timeout: float = 10.0) -> None:
        """Drain what is queued (bounded by ``timeout``) and stop the worker."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                self._q.put(_STOP, timeout=0.05)
                break
            except queue.Full:
                continue
        self._worker.join(max(0.0, deadline - time.monotonic()))

    # ----------------------------------------------------------- worker side
    def _err(self, line: str) -> None:
        # stderr itself failing must not kill anything.
        with contextlib.suppress(Exception):
            print(scrub(f"[kestrel-alerts] {line}"), file=self._stderr or sys.stderr, flush=True)

    def _record(self, action: str, inputs: Mapping[str, Any], outcome: str) -> None:
        try:
            self._audit.append(actor=ACTOR, action=action, inputs=dict(inputs), outcome=outcome)
        except Exception as exc:  # noqa: BLE001 - audit outage: stderr still has it
            self._err(f"audit unavailable ({type(exc).__name__}) for {action} {outcome}")

    def _report_drops(self) -> None:
        with self._lock:
            new = self._dropped - self._dropped_reported
            self._dropped_reported = self._dropped
        if new:
            self._err(f"{new} alert(s) dropped: queue full")
            self._record("alert.dropped", {"count": new}, "queue_full")

    def _deliver(self, item: Deliverable) -> None:
        base = {"kind": item.kind, "key": item.key, **item.meta}
        if item.key in self._sent:
            self._record("alert.skipped", base, "duplicate")
            return
        last = "unknown"
        for attempt in range(1, self._attempts + 1):
            try:
                self._sink.send(item.payload)
            except Exception as exc:  # noqa: BLE001 - any sink failure is recorded, not raised
                # Only DeliveryError text is status-only by contract; other errors could
                # carry a URL, so record their type alone.
                last = (
                    f"DeliveryError: {str(exc)[:120]}"
                    if isinstance(exc, DeliveryError)
                    else type(exc).__name__
                )
                if attempt < self._attempts:
                    self._sleep(self._backoff * attempt)
                continue
            self._sent[item.key] = None
            while len(self._sent) > _MAX_SENT:
                self._sent.popitem(last=False)
            self._record("alert.delivered", {**base, "attempts": attempt}, "ok")
            return
        self._err(f"alert delivery failed ({item.kind} {item.key}): {last}")
        self._record("alert.delivery_failed", {**base, "error": last}, "failed")

    def _run(self) -> None:
        while True:
            item = self._q.get()
            if item is _STOP:
                self._report_drops()
                return
            self._report_drops()
            if isinstance(item, Deliverable):
                try:
                    self._deliver(item)
                except Exception as exc:  # noqa: BLE001 - the worker must survive anything
                    self._err(f"alert worker error ({type(exc).__name__})")


def alert_deliverable(a: TradeAlert) -> Deliverable:
    return Deliverable(
        kind="trade_alert",
        key=a.alert_id,
        payload=slack_payload(a),
        meta={
            "action": a.action.value,
            "symbol": a.symbol,
            "strategy_id": a.strategy_id,
            "exec_mode": a.exec_mode.value,
            "fill_state": a.fill.state.value,
        },
    )
