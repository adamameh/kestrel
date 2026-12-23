"""Keep secret values out of everything a job prints or sends (hard rule 2, F59).

The last line of defence, not the first: code still keeps secrets in ``SecretStr`` and
names them in errors. Two independent filters run on every text:

* values: each value read from Secret Manager is registered by its loader. Every stretch
  of ``FRAGMENT`` characters taken from one is removed, so a message cut in the middle of
  a secret is covered too. URL-encoded, base64 and JSON-escaped forms count as well.
* patterns: Slack webhook URLs, Alpaca key IDs and secrets, credential headers, bearer
  and Google access tokens, registered or not.

``install_output_filter`` puts both in front of stdout and stderr, so a traceback, a
library's log line or a ``print`` is filtered like a job's own lines. Alert emails are
built by Cloud Monitoring from those lines; the Slack sink filters its own payload.
Not covered: native code that writes to the file descriptors directly.
"""

from __future__ import annotations

import base64
import io
import json
import re
import sys
import threading
from typing import Final, TextIO
from urllib.parse import quote

from pydantic import JsonValue

__all__ = [
    "FRAGMENT",
    "REDACTED",
    "forget_secrets",
    "install_output_filter",
    "register_secret",
    "scrub",
    "scrub_json",
]

REDACTED: Final = "[REDACTED]"
FRAGMENT: Final = 12  # this many consecutive characters of a secret are never shown

_END: Final = r"[^\s\"'\\<>,;)}\]]"  # stops at quotes, so a JSON line stays valid
_GONE: Final = re.escape(REDACTED)  # already filtered once: not to be cut in half
_PATTERNS: Final = tuple(re.compile(p) for p in (
    rf"(?i)hooks\.slack\.com(?:/|%2F)(?!services/redacted\b){_END}+",
    # A credential header or field, then its value, in any quoting.
    r"(?i)(?P<keep>\b(?:proxy-)?authorization[\\\"']*\s*[:=,]\s*(?:b(?=[\\\"']))?[\\\"']*)"
    rf"(?:(?:bearer|basic|token)\s+)?(?:{_GONE}|{_END})+",
    r"(?i)(?P<keep>\b(?:APCA-API-KEY-ID|APCA-API-SECRET-KEY|x-goog-api-key|api[_-]?key"
    r"|secret[_-]?key|key[_-]?id|access[_-]?token|client[_-]?secret|password)"
    rf"[\\\"']*\s*[:=,]\s*(?:b(?=[\\\"']))?[\\\"']*)(?:{_GONE}{_END}*|{_END}{{8,}})",
    r"(?i)(?P<keep>\bbearer\s+)[A-Za-z0-9._~+/=-]{8,}",
    r"\bya29\.[A-Za-z0-9._-]+",
    r"\b(?:PK|AK|CK)(?=[A-Z0-9]*[0-9])[A-Z0-9]{14,30}\b",  # Alpaca key ID
    # Alpaca secret: 40 to 44 letters and digits, mixed case. Never a git or SHA-256 hash.
    r"\b(?=[A-Za-z0-9]*[a-z])(?=[A-Za-z0-9]*[A-Z])(?=[A-Za-z0-9]*[0-9])[A-Za-z0-9]{40,44}\b",
))  # fmt: skip

_lock: Final = threading.Lock()
_grams: dict[int, set[str]] = {}  # fragment length -> fragments of registered secrets


def register_secret(value: str) -> None:
    """Never show ``value`` again. Loaders call this before they check or use it."""
    forms = {value, value.strip(), quote(value, safe=""), json.dumps(value)[1:-1],
             base64.b64encode(value.encode()).decode()}  # fmt: skip
    with _lock:
        for form in forms - {""}:
            n = min(FRAGMENT, len(form))
            _grams.setdefault(n, set()).update(form[i : i + n] for i in range(len(form) - n + 1))


def forget_secrets() -> None:
    """For tests only: the registry lives as long as the process."""
    with _lock:
        _grams.clear()


def _mask_values(text: str) -> str:
    with _lock:
        grams = {n: frozenset(g) for n, g in _grams.items()}
    hit = bytearray(len(text))
    for n, known in grams.items():
        for i in range(len(text) - n + 1):
            if text[i : i + n] in known:
                hit[i : i + n] = b"\x01" * n
    if not any(hit):
        return text
    out: list[str] = []
    for i, ch in enumerate(text):
        if not hit[i]:
            out.append(ch)
        elif i == 0 or not hit[i - 1]:
            out.append(REDACTED)
    return "".join(out)


def scrub(text: str) -> str:
    """``text`` without secrets. Scrub before cutting a text to length, never after."""
    text = _mask_values(text)
    for p in _PATTERNS:
        text = p.sub(lambda m: (m.groupdict().get("keep") or "") + REDACTED, text)
    return text


def scrub_json(value: JsonValue) -> JsonValue:
    """A deep copy with every string scrubbed, keys included."""
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, dict):
        return {scrub(k): scrub_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub_json(v) for v in value]
    return value


class _ScrubbedStream(io.TextIOBase):
    """Passes on whole lines, scrubbed. Deliberately offers no ``buffer`` and no
    ``fileno``: either would be a way around the filter."""

    def __init__(self, inner: TextIO) -> None:
        self._inner = inner
        self._pending = ""
        self._guard = threading.RLock()

    @property
    def encoding(self) -> str:  # type: ignore[override]
        return self._inner.encoding or "utf-8"

    def writable(self) -> bool:
        return True

    def write(self, s: str, /) -> int:
        with self._guard:
            lines, newline, rest = (self._pending + s).rpartition("\n")
            self._pending = rest
            if newline:
                self._inner.write(scrub(lines) + newline)
                self._inner.flush()
        return len(s)

    def flush(self) -> None:
        with self._guard:
            rest, self._pending = self._pending, ""
            if rest:
                self._inner.write(scrub(rest))
            self._inner.flush()


def install_output_filter() -> None:
    """Filter this process's stdout and stderr from here on. Entry points call it before
    anything else, so even an error nobody handles is printed scrubbed."""
    if not isinstance(sys.stdout, _ScrubbedStream):
        sys.stdout = _ScrubbedStream(sys.stdout)
    if not isinstance(sys.stderr, _ScrubbedStream):
        sys.stderr = _ScrubbedStream(sys.stderr)
