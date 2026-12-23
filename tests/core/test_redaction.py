"""F59: no secret value in anything a job prints or sends. All values here are fake."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

import pytest

from kestrel_core.redaction import FRAGMENT, REDACTED, register_secret, scrub, scrub_json

REPO = Path(__file__).resolve().parents[2]
KEY_ID = "PK" + "FAKE7" * 4
KEY_SECRET = "fAkE9" * 8
HOOK_TOKEN = "FAKEhookTOKEN0000000000"
HOOK = "https://hooks.slack.com/" + "services/T000/B000/" + HOOK_TOKEN
OPAQUE = "correct-horse_battery.staple~42"  # matches no pattern: only registration helps


@pytest.mark.parametrize(("text", "gone"), [
    (f"cannot reach {HOOK}", HOOK_TOKEN),
    (f"url={quote(HOOK, safe='')}", HOOK_TOKEN),
    (f"ConnectError('{HOOK}?x=1')", HOOK_TOKEN),
    (f"key {KEY_ID} refused", KEY_ID),
    (f"secret {KEY_SECRET} refused", KEY_SECRET),
    (f"{{'APCA-API-KEY-ID': '{OPAQUE}'}}", OPAQUE),
    (f"[(b'APCA-API-SECRET-KEY', b'{OPAQUE}')]", OPAQUE),
    (f"apca-api-secret-key: {OPAQUE}", OPAQUE),
    (f"Authorization: Bearer {OPAQUE}", OPAQUE),
    (f"authorization: Basic {OPAQUE}", OPAQUE),
    (f'{{"Authorization": "{OPAQUE}"}}', OPAQUE),
    (json.dumps({"m": json.dumps({"Authorization": f"Bearer {OPAQUE}"})}), OPAQUE),
    (f"sent bearer {OPAQUE}", OPAQUE),
    ("token ya29.a0FAKE-token_value", "a0FAKE"),
])  # fmt: skip
def test_known_shapes_are_removed_even_if_never_registered(text: str, gone: str) -> None:
    out = scrub(text)
    assert gone not in out
    assert REDACTED in out
    assert scrub(out) == out  # a second filter changes nothing


@pytest.mark.parametrize("text", [
    hashlib.sha256(b"x").hexdigest(),
    hashlib.sha1(b"x", usedforsecurity=False).hexdigest(),
    "2026-12-23: 6 forecasters missed (halted)",
    "PermissionDenied: 403 kst-forecaster@kestrel-agent-518402.iam.gserviceaccount.com does "
    "not have storage.objects.create access to snapshots/2026-12-23.json",
    "could not read secret 'kestrel-slack-alerts-webhook' (NotFound)",
    "https://hooks.slack.com/services/redacted",
    "PACKAGES AND BACKTESTING ARE FINE",
])  # fmt: skip
def test_ordinary_messages_are_left_alone(text: str) -> None:
    assert scrub(text) == text


def test_a_registered_value_is_removed_in_every_form() -> None:
    assert OPAQUE in scrub(OPAQUE)
    register_secret(OPAQUE + "\n")
    for form in (OPAQUE, quote(OPAQUE, safe=""), repr(OPAQUE), json.dumps({"k": OPAQUE}),
                 base64.b64encode((OPAQUE + "\n").encode()).decode()):  # fmt: skip
        assert scrub(f"a {form} b").replace(REDACTED, "").strip("a b'\"{}:k") == ""


@pytest.mark.parametrize("secret", [OPAQUE, HOOK, KEY_SECRET])
def test_a_message_cut_inside_a_secret_shows_no_usable_part(secret: str) -> None:
    register_secret(secret)
    text = f"failed with {secret} while sending"
    start = text.index(secret)
    parts = {secret[i : i + FRAGMENT] for i in range(len(secret) - FRAGMENT + 1)}
    for cut in range(start, start + len(secret) + 1):
        for shown in (scrub(text[:cut]), scrub(text[cut:])):
            assert not any(p in shown for p in parts), cut


def test_payloads_are_scrubbed_at_every_depth() -> None:
    register_secret(OPAQUE)
    out = scrub_json({"text": HOOK, "blocks": [{"t": [OPAQUE, 1, None, True]}], OPAQUE: 1.5})
    assert OPAQUE not in str(out)
    assert HOOK_TOKEN not in str(out)
    assert isinstance(out, dict)
    assert out["blocks"] == [{"t": [REDACTED, 1, None, True]}]


PROGRAM = """
import logging, sys, warnings
from kestrel_core.redaction import install_output_filter, register_secret
install_output_filter(); install_output_filter()
S = sys.argv[1]
register_secret(S)
print("printed", S)
sys.stdout.write("split " + S[:9]); sys.stdout.write(S[9:] + "\\n")
print("to stderr", S, file=sys.stderr)
logging.getLogger("some.library").warning("logged %s", S)
warnings.warn("warned " + S)
assert not hasattr(sys.stdout, "buffer")
print("no newline at the end", end="")
def inner():
    raise RuntimeError("raised " + S)
try:
    inner()
except RuntimeError as exc:
    raise ValueError("wrapped " + S) from exc
"""


def test_prints_logs_warnings_and_an_unhandled_traceback_are_all_filtered() -> None:
    r = subprocess.run([sys.executable, "-c", PROGRAM, OPAQUE],  # noqa: S603 - our own code
                       capture_output=True, text=True,
                       check=False, cwd=REPO)  # fmt: skip
    out = r.stdout + r.stderr
    assert r.returncode == 1
    for said in ("printed", "split", "to stderr", "logged", "warned", "raised", "wrapped",
                 "no newline at the end", "Traceback"):  # fmt: skip
        assert said in out, said
    assert not any(OPAQUE[i : i + FRAGMENT] in out for i in range(len(OPAQUE) - FRAGMENT + 1))


def test_every_read_from_secret_manager_registers_the_value() -> None:
    readers = [p for d in ("packages", "services", "scripts") for p in (REPO / d).rglob("*.py")
               if ".venv" not in p.parts and "access_secret_version" in p.read_text()]  # fmt: skip
    assert {p.name for p in readers} == {"slack.py", "credentials.py"}
    for p in readers:
        text = p.read_text()
        assert len(re.findall(r"access_secret_version", text)) == 1, p
        assert re.search(r"^ +register_secret\(value\)$", text, re.MULTILINE), p
