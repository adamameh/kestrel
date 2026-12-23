"""Slack incoming-webhook sink. The webhook URL is a secret (hard rule 2).

* Loaded from Secret Manager by NAME (``kestrel-slack-alerts-webhook``) straight into
  ``SecretStr``; only ``kestrel-slack-*`` names may load here.
* The URL must be ``https://hooks.slack.com/services/...`` with no port, userinfo,
  query or fragment; anything else is refused before a socket opens.
* Errors, logs and reprs carry the HTTP status only, never the URL or the body we
  sent. httpx2 exceptions are not chained (their messages can include the URL).
* httpx2 logs request URLs; the client only ever sees a placeholder path and the
  real (secret) path is substituted in the transport at send time.
* Every payload is scrubbed of secrets just before it is sent (kestrel_core.redaction).
* No redirects are followed; every request has a hard timeout.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any, Final, Protocol
from urllib.parse import urlsplit

import httpx2
from pydantic import SecretStr

from kestrel_core.config import SecretRef
from kestrel_core.redaction import register_secret, scrub_json

__all__ = [
    "SLACK_HOST",
    "WEBHOOK_SECRET",
    "AlertSink",
    "DeliveryError",
    "SecretAccessor",
    "SlackWebhookSink",
    "WebhookConfigError",
    "load_webhook_url",
]

SLACK_HOST: Final = "hooks.slack.com"
WEBHOOK_SECRET: Final = SecretRef(name="kestrel-slack-alerts-webhook")
_NAME_RE: Final = re.compile(r"^kestrel-slack-[a-z0-9-]+$")
_PATH_RE: Final = re.compile(r"^/services/[A-Za-z0-9/_-]{10,200}$")

SecretAccessor = Callable[[str], bytes]


class WebhookConfigError(RuntimeError):
    """The webhook secret is missing, unreadable or not a Slack webhook URL."""


class DeliveryError(RuntimeError):
    """Slack did not accept the message. Carries a status or error type only."""


class AlertSink(Protocol):
    def send(self, payload: Mapping[str, Any]) -> None: ...


def _check_url(url: str) -> None:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise WebhookConfigError("webhook URL is malformed") from None
    if (
        parts.scheme != "https"
        or parts.hostname != SLACK_HOST
        or port is not None
        or parts.username is not None
        or parts.password is not None
        or parts.query
        or parts.fragment
        or not _PATH_RE.match(parts.path)
    ):
        raise WebhookConfigError("webhook URL is not an https://hooks.slack.com/services/ URL")


def _secret_manager_accessor() -> SecretAccessor:
    from google.cloud import secretmanager  # noqa: PLC0415 - lazy: tests need no creds

    client = secretmanager.SecretManagerServiceClient()

    def access(resource: str) -> bytes:
        return bytes(client.access_secret_version(name=resource).payload.data)

    return access


def load_webhook_url(
    project_id: str, ref: SecretRef = WEBHOOK_SECRET, *, accessor: SecretAccessor | None = None
) -> SecretStr:
    if not _NAME_RE.match(ref.name):
        raise WebhookConfigError(f"refusing to load secret {ref.name!r}: name not allowed here")
    acc = accessor if accessor is not None else _secret_manager_accessor()
    try:
        raw = acc(ref.resource_path(project_id))
    except Exception as exc:  # noqa: BLE001 - report the name and type only
        raise WebhookConfigError(
            f"could not read secret {ref.name!r} ({type(exc).__name__})"
        ) from None
    try:
        value = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise WebhookConfigError(f"secret {ref.name!r} is not UTF-8") from None
    register_secret(value)
    if not value:
        raise WebhookConfigError(f"secret {ref.name!r} is empty")
    _check_url(value)
    return SecretStr(value)


_PLACEHOLDER_PATH: Final = "/services/redacted"


class _SecretPathTransport(httpx2.BaseTransport):
    """Puts the secret webhook path into the request only at send time.

    httpx2 logs each request URL at INFO from the client layer. The client only ever
    sees ``https://hooks.slack.com/services/redacted``; this transport swaps in the
    real path just before handing the request to the network transport.
    """

    def __init__(self, inner: httpx2.BaseTransport, url: SecretStr) -> None:
        self._inner = inner
        self._url = url

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.host != SLACK_HOST or request.url.path != _PLACEHOLDER_PATH:
            raise DeliveryError("refusing request to an unexpected URL")
        # A new request object: the client's own request (which it logs) keeps the
        # placeholder URL.
        real = httpx2.Request(
            request.method,
            self._url.get_secret_value(),
            headers=request.headers,
            content=request.read(),
            extensions=request.extensions,
        )
        return self._inner.handle_request(real)

    def close(self) -> None:
        self._inner.close()


class SlackWebhookSink:
    def __init__(
        self,
        url: SecretStr,
        *,
        timeout: float = 5.0,
        transport: httpx2.BaseTransport | None = None,
    ) -> None:
        _check_url(url.get_secret_value())
        inner = transport if transport is not None else httpx2.HTTPTransport()
        self._client = httpx2.Client(
            transport=_SecretPathTransport(inner, url), timeout=timeout, follow_redirects=False
        )

    def __repr__(self) -> str:
        return "SlackWebhookSink(url=**********)"

    def close(self) -> None:
        self._client.close()

    def send(self, payload: Mapping[str, Any]) -> None:
        clean = scrub_json(dict(payload))
        try:
            resp = self._client.post(f"https://{SLACK_HOST}{_PLACEHOLDER_PATH}", json=clean)
        except Exception as exc:  # noqa: BLE001 - never chain: messages can carry the URL
            raise DeliveryError(f"slack request failed ({type(exc).__name__})") from None
        if resp.status_code != 200:
            raise DeliveryError(f"slack returned HTTP {resp.status_code}")
