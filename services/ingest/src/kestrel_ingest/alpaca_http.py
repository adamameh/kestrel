"""Read-only Alpaca HTTP client for market data and the session calendar.

This is deliberately NOT alpaca-py and has no trading client. Every request is
a GET to an allowlisted (host, path) pair; anything else raises before a socket
is opened. The data account's keys can still place paper orders at Alpaca, so
this module is the guard: there is no code path here that can reach an order,
position, or account-mutation endpoint.

Keys are held as ``SecretStr`` and only placed into request headers. Errors,
logs and reprs carry the path and status code, never headers or keys.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import Any, Final
from urllib.parse import urlsplit

import httpx2
from pydantic import SecretStr

from kestrel_core.config import PAPER_BROKER_HOST

__all__ = [
    "CALENDAR_URL",
    "CORPORATE_ACTIONS_URL",
    "DATA_HOST",
    "INGEST_ALLOWED",
    "STOCK_BARS_URL",
    "AlpacaCredentials",
    "AlpacaHTTPError",
    "DisallowedRequest",
    "RateLimiter",
    "ReadOnlyAlpacaClient",
    "RequestBudgetExceeded",
]

log = logging.getLogger(__name__)

DATA_HOST: Final = "data.alpaca.markets"
STOCK_BARS_URL: Final = f"https://{DATA_HOST}/v2/stocks/bars"
CORPORATE_ACTIONS_URL: Final = f"https://{DATA_HOST}/v1/corporate-actions"
# The calendar lives on the (paper) trading host. It is a read-only GET.
CALENDAR_URL: Final = f"https://{PAPER_BROKER_HOST}/v2/calendar"

INGEST_ALLOWED: Final[frozenset[tuple[str, str]]] = frozenset(
    {
        (DATA_HOST, "/v2/stocks/bars"),
        (DATA_HOST, "/v1/corporate-actions"),
        (PAPER_BROKER_HOST, "/v2/calendar"),
    }
)

_RETRYABLE_STATUS: Final = frozenset({429, 500, 502, 503, 504})
_MAX_ERROR_BODY: Final = 300


@dataclass(frozen=True)
class AlpacaCredentials:
    """An Alpaca key pair. ``SecretStr`` keeps values out of repr and str."""

    key_id: SecretStr
    secret_key: SecretStr


class DisallowedRequest(RuntimeError):  # noqa: N818 - names a refusal
    """The URL is not on this client's allowlist. Nothing was sent."""


class RequestBudgetExceeded(RuntimeError):  # noqa: N818 - names a state
    """The run hit its maximum number of API requests. Nothing more is sent."""


class AlpacaHTTPError(RuntimeError):
    """A non-retryable or exhausted HTTP failure. Carries path and status only."""

    def __init__(self, path: str, status: int | None, detail: str) -> None:
        self.path = path
        self.status = status
        super().__init__(f"GET {path} failed: status={status} {detail}")


class RateLimiter:
    """Token bucket: at most ``per_minute`` requests in any rolling minute (approx)."""

    def __init__(
        self,
        per_minute: int = 190,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if per_minute < 1:
            raise ValueError("per_minute must be >= 1")
        self._rate = per_minute / 60.0
        self._capacity = float(per_minute)
        self._tokens = float(per_minute)
        self._monotonic = monotonic
        self._sleep = sleep
        self._last = monotonic()

    def acquire(self) -> None:
        while True:
            now = self._monotonic()
            self._tokens = min(self._capacity, self._tokens + (now - self._last) * self._rate)
            self._last = now
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return
            self._sleep((1.0 - self._tokens) / self._rate)

    def drain(self) -> None:
        """Called after a 429: assume the server's window is spent."""
        self._tokens = 0.0
        self._last = self._monotonic()


def _safe_body(resp: httpx2.Response) -> str:
    # Alpaca error bodies are short JSON messages. They are third-party text:
    # keep them printable and short. They never contain our request headers.
    text = resp.text[:_MAX_ERROR_BODY]
    return "".join(ch if ch.isprintable() else "?" for ch in text)


def _retry_after_seconds(resp: httpx2.Response, now_epoch: float) -> float | None:
    ra = resp.headers.get("Retry-After")
    if ra:
        try:
            return max(0.0, float(ra))
        except ValueError:
            try:
                return max(0.0, parsedate_to_datetime(ra).timestamp() - now_epoch)
            except (TypeError, ValueError):
                pass
    reset = resp.headers.get("X-RateLimit-Reset")
    if reset:
        try:
            return max(0.0, float(reset) - now_epoch)
        except ValueError:
            return None
    return None


class ReadOnlyAlpacaClient:
    """GET-only client restricted to an allowlist of (host, path) pairs."""

    def __init__(  # noqa: PLR0913 - keyword-only knobs, all injectable for tests
        self,
        credentials: AlpacaCredentials,
        *,
        allowed: frozenset[tuple[str, str]] = INGEST_ALLOWED,
        transport: httpx2.BaseTransport | None = None,
        limiter: RateLimiter | None = None,
        max_requests: int | None = None,
        max_retries: int = 6,
        backoff_base: float = 1.0,
        backoff_cap: float = 60.0,
        sleep: Callable[[float], None] = time.sleep,
        wall_clock: Callable[[], float] = time.time,
        timeout: float = 30.0,
    ) -> None:
        if not allowed:
            raise ValueError("allowlist must not be empty")
        self._creds = credentials
        self._allowed = allowed
        self._limiter = limiter if limiter is not None else RateLimiter(sleep=sleep)
        self._max_requests = max_requests
        self._max_retries = max_retries
        self._backoff_base = backoff_base
        self._backoff_cap = backoff_cap
        self._sleep = sleep
        self._wall_clock = wall_clock
        self._client = httpx2.Client(transport=transport, timeout=timeout, follow_redirects=False)
        self.request_count = 0

    def __repr__(self) -> str:
        return f"ReadOnlyAlpacaClient(requests={self.request_count})"

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> ReadOnlyAlpacaClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _check_allowed(self, url: str) -> str:
        parts = urlsplit(url)
        if (
            parts.scheme != "https"
            or parts.hostname is None
            or parts.port is not None
            or parts.username is not None
            or parts.password is not None
            or parts.query
            or parts.fragment
            or (parts.hostname, parts.path) not in self._allowed
        ):
            raise DisallowedRequest("URL is not on the read-only allowlist; nothing sent")
        return parts.path

    def _headers(self) -> dict[str, str]:
        return {
            "APCA-API-KEY-ID": self._creds.key_id.get_secret_value(),
            "APCA-API-SECRET-KEY": self._creds.secret_key.get_secret_value(),
            "Accept": "application/json",
        }

    def get_json(self, url: str, params: Mapping[str, str | int] | None = None) -> Any:
        """GET ``url`` and return parsed JSON. Retries 429/5xx/transport errors."""
        path = self._check_allowed(url)
        attempt = 0
        while True:
            if self._max_requests is not None and self.request_count >= self._max_requests:
                raise RequestBudgetExceeded(
                    f"request budget of {self._max_requests} reached; stopping"
                )
            self._limiter.acquire()
            self.request_count += 1
            try:
                resp = self._client.get(url, params=dict(params or {}), headers=self._headers())
            except httpx2.TransportError as exc:
                detail = f"transport error {type(exc).__name__}"
                wait = None
            except Exception as exc:  # noqa: BLE001 - e.g. header encoding; never echo it
                raise AlpacaHTTPError(
                    path, None, f"request failed ({type(exc).__name__})"
                ) from None
            else:
                if 200 <= resp.status_code < 300:
                    try:
                        return resp.json()
                    except ValueError:
                        raise AlpacaHTTPError(path, resp.status_code, "body is not JSON") from None
                if resp.status_code not in _RETRYABLE_STATUS:
                    raise AlpacaHTTPError(path, resp.status_code, _safe_body(resp))
                detail = _safe_body(resp)
                wait = None
                if resp.status_code == 429:
                    self._limiter.drain()
                    wait = _retry_after_seconds(resp, self._wall_clock())
            attempt += 1
            if attempt > self._max_retries:
                raise AlpacaHTTPError(path, None, f"retries exhausted: {detail}")
            if wait is None:
                wait = min(self._backoff_cap, self._backoff_base * (2 ** (attempt - 1)))
            elif wait > self._backoff_cap:
                # Do not retry early and burn budget on more 429s; stop instead.
                raise AlpacaHTTPError(path, 429, f"server asked to wait {wait:.0f}s; stopping")
            log.warning("GET %s retry %d in %.1fs", path, attempt, wait)
            self._sleep(wait)
