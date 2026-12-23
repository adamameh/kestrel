"""F59, go-live blocker: an error holding a webhook or key never reaches a log line, an
alert (the owner's email is built from that line) or Slack. All values here are fake."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr
from scripts import forecast_cloud as job
from scripts import forecast_govern
from tests.validation import test_forecast_cloud as h

from kestrel_alerts.slack import SlackWebhookSink, load_webhook_url
from kestrel_core.redaction import FRAGMENT, REDACTED
from kestrel_ingest.credentials import load_data_credentials

c = h.c  # the fixture
REPO = Path(__file__).resolve().parents[2]
TOKEN = "FAKEhookTOKEN0000000000"
HOOK = "https://hooks.slack.com/" + "services/T000/B000/" + TOKEN
KEY_ID = "PK" + "FAKE7" * 4
KEY_SECRET = "fAkE9" * 8
OPAQUE = "correct-horse_battery.staple~42"  # no known shape: a value from Secret Manager
BEARER = "FAKE-bearer-value-000"
LEAK = (f"POST {HOOK} headers {{'APCA-API-KEY-ID': '{KEY_ID}', 'APCA-API-SECRET-KEY': "
        f"'{KEY_SECRET}', 'Authorization': 'Bearer {BEARER}'}} body {OPAQUE}")  # fmt: skip
SECRETS = (TOKEN, KEY_ID, KEY_SECRET, BEARER, OPAQUE)


def _clean(text: str) -> bool:
    return not any(s[i : i + FRAGMENT] in text for s in SECRETS
                   for i in range(len(s) - FRAGMENT + 1))  # fmt: skip


@pytest.fixture(autouse=True)
def _loaded() -> None:
    """As in a job: whatever Secret Manager returned has been read by the loader."""
    values = {"alpaca-data-key-id": KEY_ID, "alpaca-data-secret-key": OPAQUE}
    load_data_credentials(
        "proj-123456", accessor=lambda r: next(v for k, v in values.items() if k in r).encode()
    )


def _raises(*_a: Any, **_kw: Any) -> Any:
    raise RuntimeError(LEAK)


@pytest.mark.parametrize("broken", [
    (job, "cmd_ingest", "ingest"),
    (job, "cmd_forecast", "forecast"),
    (job, "cmd_digest", "digest"),
    (forecast_govern, "_govern", "govern"),
    (forecast_govern, "_init", "init"),
])  # fmt: skip
def test_a_failing_job_alerts_without_the_secret(
    c: h.Cloud, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
    broken: tuple[Any, str, str],
) -> None:  # fmt: skip
    module, step, command = broken
    assert not _clean(LEAK)
    monkeypatch.setattr(module, step, _raises)
    assert c.run(command) == 1
    out = "".join(capsys.readouterr())
    line = json.loads(out.strip().splitlines()[-1])  # still one valid line for the alert
    assert line["kestrel_alert"] == "job_failed"
    assert REDACTED in line["message"]
    assert _clean(out)


@pytest.mark.parametrize("pad", range(0, 300, 23))
def test_an_error_cut_to_length_inside_a_secret_is_clean(
    c: h.Cloud, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, pad: int
) -> None:
    """Governance shortens some errors before it alerts: here at every offset."""

    def drain(_decide: Any) -> Any:
        raise RuntimeError("x" * pad + LEAK)

    c.run("init")
    c.at(h.D1, 20)
    c.run("ingest")
    monkeypatch.setattr(c, "drain", drain)
    capsys.readouterr()
    c.at(h.D1, 23)
    assert c.run("govern") == 1
    out = "".join(capsys.readouterr())
    assert "drain_stopped" in out
    assert _clean(out)


def test_ordinary_lines_carry_no_secret_either(capsys: pytest.CaptureFixture[str]) -> None:
    job.info("access", LEAK)
    job.alert(LEAK, "a" * 480 + LEAK)
    out = capsys.readouterr().out
    assert len(out.splitlines()) == 2
    assert all(json.loads(x) for x in out.splitlines())
    assert _clean(out)


def test_a_slack_message_is_scrubbed_and_still_delivered() -> None:
    seen: list[httpx2.Request] = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return httpx2.Response(200)

    sink = SlackWebhookSink(SecretStr(HOOK), transport=httpx2.MockTransport(answer))
    sink.send({"text": f"digest {LEAK}", "blocks": [{"text": {"text": OPAQUE}}]})
    assert str(seen[0].url) == HOOK  # the address itself is not touched
    body = seen[0].content.decode()
    assert "digest" in body
    assert _clean(body)


def test_a_webhook_is_registered_before_it_is_checked(capsys: pytest.CaptureFixture[str]) -> None:
    wrong = "not-a-webhook/but~still.a_secret"
    with pytest.raises(RuntimeError):
        load_webhook_url("proj-123456", accessor=lambda _r: wrong.encode())
    job.alert("x", f"later error mentions {wrong}")
    assert wrong not in capsys.readouterr().out


@pytest.mark.parametrize("args", [
    ["scripts.forecast_cloud", "digest"], ["scripts.governance_job", "forecast-govern"],
])  # fmt: skip
def test_an_error_before_the_jobs_own_handling_is_scrubbed(args: list[str]) -> None:
    """The real entry points, as Cloud Run starts them: a bad setting fails before any
    ``try``, and Python prints the traceback itself. No network is reached."""
    env = {"PATH": os.environ["PATH"], "KESTREL_MODE": f"Authorization={BEARER}"}
    r = subprocess.run([sys.executable, "-m", *args],  # noqa: S603 - our own code
                       capture_output=True, text=True,
                       check=False, cwd=REPO, env=env)  # fmt: skip
    assert r.returncode != 0
    assert "Traceback" in r.stderr
    assert _clean(r.stdout + r.stderr)


@pytest.mark.parametrize("name", ["forecast_cloud", "governance_job"])
def test_the_filter_is_the_first_thing_an_entry_point_does(name: str) -> None:
    tree = ast.parse((REPO / "scripts" / f"{name}.py").read_text())
    last = tree.body[-1]
    assert isinstance(last, ast.If)
    assert [ast.unparse(s) for s in last.body] == [
        "install_output_filter()", "raise SystemExit(main())"]  # fmt: skip
