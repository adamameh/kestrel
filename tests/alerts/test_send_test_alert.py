"""send_test_alert: TEST label, dry by default, URL never printed. No network."""

from __future__ import annotations

import json

import httpx2
import pytest
from scripts import send_test_alert

from kestrel_alerts.slack import SlackWebhookSink

FAKE_URL = "https://hooks.slack.com/services/TFAKE0000/BFAKE0000/fakefakefakefakefake"
SECRET_PART = "fakefakefakefakefake"


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KESTREL_MODE", "paper")
    monkeypatch.setenv("KESTREL_GCP_PROJECT_ID", "kestrel-agent-518402")


def test_payload_is_labelled_test() -> None:
    text = send_test_alert.build_test_payload()["text"]
    assert text.startswith("*[TEST]")
    assert "NOT a signal" in text
    assert "BUY QQQ | fixture-orb | ALERT_ONLY" in text
    assert text.rstrip().endswith("_[TEST] end_")


def test_without_yes_sends_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    def acc(_r: str) -> bytes:
        raise AssertionError("secret read without --yes")

    assert send_test_alert.run([], accessor=acc) == 0
    assert "nothing sent" in capsys.readouterr().out


def test_sends_once_and_never_prints_url(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[httpx2.Request] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        seen.append(req)
        return httpx2.Response(200, text="ok")

    real_init = SlackWebhookSink.__init__

    def init(self: SlackWebhookSink, url: object, **_kw: object) -> None:
        real_init(self, url, transport=httpx2.MockTransport(handler))  # type: ignore[arg-type]

    monkeypatch.setattr(SlackWebhookSink, "__init__", init)
    rc = send_test_alert.run(["--yes"], accessor=lambda _r: FAKE_URL.encode())
    out = capsys.readouterr()
    assert rc == 0
    assert len(seen) == 1
    assert json.loads(seen[0].content)["text"].startswith("*[TEST]")
    assert SECRET_PART not in out.out + out.err


def test_bad_secret_reports_without_url(capsys: pytest.CaptureFixture[str]) -> None:
    rc = send_test_alert.run(["--yes"], accessor=lambda _r: b"https://evil.example/x")
    out = capsys.readouterr()
    assert rc == 1
    assert "NOT sent" in out.err
    assert "evil.example" not in out.err
