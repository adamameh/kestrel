"""Slack sink secret handling and non-blocking dispatcher. No network: MockTransport."""

from __future__ import annotations

import io
import json
import logging
import threading
import time
from collections.abc import Mapping
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr
from tests.alerts.helpers import T_OPEN, exit_signal

from kestrel_alerts.builder import build_exit_alert
from kestrel_alerts.dispatch import AlertDispatcher, Deliverable, alert_deliverable
from kestrel_alerts.slack import (
    DeliveryError,
    SlackWebhookSink,
    WebhookConfigError,
    load_webhook_url,
)
from kestrel_core.audit import InMemoryAuditLog
from kestrel_core.clock import FakeClock
from kestrel_core.config import SecretRef

FAKE_URL = "https://hooks.slack.com/services/TFAKE0000/BFAKE0000/fakefakefakefakefake"
SECRET_PART = "fakefakefakefakefake"


def _transport(status: int = 200, seen: list[httpx2.Request] | None = None) -> httpx2.MockTransport:
    def handler(req: httpx2.Request) -> httpx2.Response:
        if seen is not None:
            seen.append(req)
        return httpx2.Response(status, text="ok" if status == 200 else "invalid_payload")

    return httpx2.MockTransport(handler)


# ----------------------------------------------------------------- secret loading


def test_load_webhook_by_name_only() -> None:
    paths: list[str] = []

    def acc(resource: str) -> bytes:
        paths.append(resource)
        return (FAKE_URL + "\n").encode()

    url = load_webhook_url("kestrel-agent-518402", accessor=acc)
    assert url.get_secret_value() == FAKE_URL
    assert paths == [
        "projects/kestrel-agent-518402/secrets/kestrel-slack-alerts-webhook/versions/latest"
    ]
    assert SECRET_PART not in repr(url)
    assert SECRET_PART not in str(url)


def test_refuses_other_secret_names() -> None:
    with pytest.raises(WebhookConfigError, match="not allowed"):
        load_webhook_url(
            "kestrel-agent-518402",
            SecretRef(name="alpaca-paper-secret-key"),
            accessor=lambda _r: b"",
        )


@pytest.mark.parametrize(
    "value",
    [
        "",
        "http://hooks.slack.com/services/TFAKE0000/BFAKE0000/fakefakefake",
        "https://hooks.slack.com.evil.example/services/TFAKE0000/BFAKE0000/x",
        "https://evil.example/services/TFAKE0000/BFAKE0000/fakefakefake",
        "https://u:p@hooks.slack.com/services/TFAKE0000/BFAKE0000/fakefakefake",
        "https://hooks.slack.com:8443/services/TFAKE0000/BFAKE0000/fakefakefake",
        "https://hooks.slack.com/services/TFAKE0000/BFAKE0000/fakefakefake?x=1",
        "https://hooks.slack.com/api/other",
    ],
)
def test_rejects_non_slack_urls_without_echoing(value: str) -> None:
    with pytest.raises(WebhookConfigError) as ei:
        load_webhook_url("kestrel-agent-518402", accessor=lambda _r: value.encode())
    if value:
        assert value not in str(ei.value)
        assert "fakefake" not in str(ei.value)


def test_accessor_error_names_secret_only() -> None:
    def acc(_resource: str) -> bytes:
        raise PermissionError(f"denied for {FAKE_URL}")

    with pytest.raises(WebhookConfigError) as ei:
        load_webhook_url("kestrel-agent-518402", accessor=acc)
    assert SECRET_PART not in str(ei.value)
    assert ei.value.__cause__ is None
    assert ei.value.__suppress_context__


# ----------------------------------------------------------------- sink


def test_sink_posts_json_and_hides_url() -> None:
    seen: list[httpx2.Request] = []
    sink = SlackWebhookSink(SecretStr(FAKE_URL), transport=_transport(seen=seen))
    sink.send({"text": "hello"})
    assert len(seen) == 1
    assert seen[0].method == "POST"
    assert str(seen[0].url) == FAKE_URL
    assert json.loads(seen[0].content) == {"text": "hello"}
    assert SECRET_PART not in repr(sink)


def test_sink_error_carries_status_only() -> None:
    sink = SlackWebhookSink(SecretStr(FAKE_URL), transport=_transport(status=404))
    with pytest.raises(DeliveryError) as ei:
        sink.send({"text": "x"})
    assert str(ei.value) == "slack returned HTTP 404"


def test_sink_transport_error_not_chained() -> None:
    def boom(req: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError(f"cannot reach {req.url}")

    sink = SlackWebhookSink(SecretStr(FAKE_URL), transport=httpx2.MockTransport(boom))
    with pytest.raises(DeliveryError) as ei:
        sink.send({"text": "x"})
    assert SECRET_PART not in str(ei.value)
    assert ei.value.__cause__ is None
    assert ei.value.__suppress_context__


def test_sink_does_not_follow_redirects() -> None:
    def redirect(_req: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(302, headers={"Location": "https://evil.example/x"})

    sink = SlackWebhookSink(SecretStr(FAKE_URL), transport=httpx2.MockTransport(redirect))
    with pytest.raises(DeliveryError, match="302"):
        sink.send({"text": "x"})


# ----------------------------------------------------------------- dispatcher


class RecordingSink:
    def __init__(self, *, fail: int = 0, delay: float = 0.0, gate: threading.Event | None = None):
        self.sent: list[Mapping[str, Any]] = []
        self.fail = fail
        self.delay = delay
        self.gate = gate

    def send(self, payload: Mapping[str, Any]) -> None:
        if self.gate is not None:
            self.gate.wait(5)
        if self.delay:
            time.sleep(self.delay)
        if self.fail:
            self.fail -= 1
            raise DeliveryError("slack returned HTTP 500")
        self.sent.append(payload)


def _item(key: str = "k1") -> Deliverable:
    return Deliverable(kind="trade_alert", key=key, payload={"text": key}, meta={})


def _audit() -> InMemoryAuditLog:
    return InMemoryAuditLog(FakeClock(T_OPEN))


def test_delivers_and_audits() -> None:
    sink, audit = RecordingSink(), _audit()
    d = AlertDispatcher(sink, audit, sleep=lambda _s: None)
    a = build_exit_alert(exit_signal(), clock=FakeClock(T_OPEN))
    assert d.submit(alert_deliverable(a))
    d.close()
    assert len(sink.sent) == 1
    e = audit.entries()[-1]
    assert e.action == "alert.delivered"
    assert e.inputs["action"] == "EXIT"


def test_submit_never_blocks_on_hung_sink() -> None:
    gate = threading.Event()  # sink hangs until released
    d = AlertDispatcher(RecordingSink(gate=gate), _audit(), maxsize=2, stderr=io.StringIO())
    t0 = time.monotonic()
    results = [d.submit(_item(f"k{i}")) for i in range(50)]
    elapsed = time.monotonic() - t0
    assert elapsed < 0.5  # 50 submits while the sink is stuck
    assert results.count(False) >= 47  # queue of 2 (+1 in flight)
    assert d.dropped == results.count(False)
    gate.set()
    d.close()


def test_drops_are_audited_by_worker_and_written_to_stderr() -> None:
    gate, err, audit = threading.Event(), io.StringIO(), _audit()
    d = AlertDispatcher(RecordingSink(gate=gate), audit, maxsize=1, stderr=err)
    for i in range(10):
        d.submit(_item(f"k{i}"))
    gate.set()
    d.close()
    assert "alert(s) dropped: queue full" in err.getvalue()
    drops = [e for e in audit.entries() if e.action == "alert.dropped"]
    assert sum(int(str(e.inputs["count"])) for e in drops) == d.dropped


def test_failed_delivery_goes_to_audit_and_stderr() -> None:
    err, audit = io.StringIO(), _audit()
    d = AlertDispatcher(RecordingSink(fail=5), audit, attempts=2, stderr=err, sleep=lambda _s: None)
    d.submit(_item())
    d.close()
    assert "alert delivery failed (trade_alert k1)" in err.getvalue()
    e = audit.entries()[-1]
    assert e.action == "alert.delivery_failed"
    assert e.outcome == "failed"


def test_retry_then_success() -> None:
    sink, audit = RecordingSink(fail=1), _audit()
    d = AlertDispatcher(sink, audit, attempts=2, sleep=lambda _s: None)
    d.submit(_item())
    d.close()
    assert len(sink.sent) == 1
    assert audit.entries()[-1].inputs["attempts"] == 2


def test_duplicate_key_sent_once() -> None:
    sink = RecordingSink()
    d = AlertDispatcher(sink, _audit(), sleep=lambda _s: None)
    d.submit(_item("same"))
    d.submit(_item("same"))
    d.close()
    assert len(sink.sent) == 1


def test_audit_outage_still_reaches_stderr() -> None:
    class DeadAudit(InMemoryAuditLog):
        def append(self, **_kw: Any) -> Any:
            raise RuntimeError("audit down")

    err = io.StringIO()
    d = AlertDispatcher(
        RecordingSink(fail=9), DeadAudit(FakeClock(T_OPEN)), stderr=err, sleep=lambda _s: None
    )
    assert d.submit(_item())
    d.close()
    out = err.getvalue()
    assert "alert delivery failed" in out
    assert "audit unavailable (RuntimeError)" in out


def test_webhook_url_never_logged_or_audited(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    err, audit = io.StringIO(), _audit()
    sink = SlackWebhookSink(SecretStr(FAKE_URL), transport=_transport(status=500))
    d = AlertDispatcher(sink, audit, stderr=err, sleep=lambda _s: None)
    d.submit(_item())
    d.close()
    sink.close()
    blob = (
        err.getvalue()
        + caplog.text
        + json.dumps([e.model_dump(mode="json") for e in audit.entries()])
    )
    assert SECRET_PART not in blob
    assert "slack returned HTTP 500" in blob


def test_unknown_sink_error_text_not_recorded() -> None:
    class LeakySink:
        def send(self, payload: Mapping[str, Any]) -> None:  # noqa: ARG002
            raise RuntimeError(f"failed posting to {FAKE_URL}")

    err, audit = io.StringIO(), _audit()
    d = AlertDispatcher(LeakySink(), audit, stderr=err, sleep=lambda _s: None)
    d.submit(_item())
    d.close()
    blob = err.getvalue() + json.dumps([e.model_dump(mode="json") for e in audit.entries()])
    assert SECRET_PART not in blob
    assert "RuntimeError" in blob
