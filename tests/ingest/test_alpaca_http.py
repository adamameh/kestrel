"""Read-only client: allowlist, retries, rate limiting, request budget, no key leaks."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr
from tests.ingest.fakes import FAKE_KEY_ID, FAKE_SECRET, creds

from kestrel_ingest.alpaca_http import (
    CALENDAR_URL,
    INGEST_ALLOWED,
    STOCK_BARS_URL,
    AlpacaCredentials,
    AlpacaHTTPError,
    DisallowedRequest,
    RateLimiter,
    ReadOnlyAlpacaClient,
    RequestBudgetExceeded,
)


def _client(
    handler: Callable[[httpx2.Request], httpx2.Response], **kw: Any
) -> tuple[ReadOnlyAlpacaClient, list[float]]:
    sleeps: list[float] = []
    kw.setdefault("limiter", RateLimiter(10_000, sleep=lambda _s: None))
    c = ReadOnlyAlpacaClient(
        creds(), transport=httpx2.MockTransport(handler), sleep=sleeps.append, **kw
    )
    return c, sleeps


def test_ingest_allowlist_is_exactly_data_and_calendar() -> None:
    assert {
        ("data.alpaca.markets", "/v2/stocks/bars"),
        ("data.alpaca.markets", "/v1/corporate-actions"),
        ("paper-api.alpaca.markets", "/v2/calendar"),
    } == INGEST_ALLOWED


@pytest.mark.parametrize(
    "url",
    [
        "https://paper-api.alpaca.markets/v2/orders",
        "https://paper-api.alpaca.markets/v2/positions",
        "https://paper-api.alpaca.markets/v2/account",
        "https://data.alpaca.markets/v2/stocks/bars/latest",
        "http://data.alpaca.markets/v2/stocks/bars",
        "https://data.alpaca.markets:8443/v2/stocks/bars",
        "https://user:pw@data.alpaca.markets/v2/stocks/bars",
        "https://data.alpaca.markets/v2/stocks/bars?symbols=SPY",
        "https://evil.example/v2/stocks/bars",
    ],
)
def test_disallowed_urls_never_reach_the_transport(url: str) -> None:
    calls: list[httpx2.Request] = []

    def handler(r: httpx2.Request) -> httpx2.Response:
        calls.append(r)
        return httpx2.Response(200, json={})

    c, _ = _client(handler)
    with pytest.raises(DisallowedRequest):
        c.get_json(url)
    assert calls == []
    assert c.request_count == 0


def test_client_exposes_no_write_methods() -> None:
    public = {n for n in dir(ReadOnlyAlpacaClient) if not n.startswith("_")}
    assert public == {"get_json", "close"}


def test_sends_auth_headers_and_get_only() -> None:
    seen: list[httpx2.Request] = []

    def handler(r: httpx2.Request) -> httpx2.Response:
        seen.append(r)
        return httpx2.Response(200, json=[])

    c, _ = _client(handler)
    assert c.get_json(CALENDAR_URL, {"start": "2026-01-01", "end": "2026-01-02"}) == []
    assert seen[0].method == "GET"
    assert seen[0].headers["APCA-API-KEY-ID"] == FAKE_KEY_ID
    assert seen[0].url.params["start"] == "2026-01-01"


def test_keys_never_in_repr_or_errors() -> None:
    def handler(_r: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(403, json={"message": "forbidden"})

    c, _ = _client(handler)
    with pytest.raises(AlpacaHTTPError) as ei:
        c.get_json(STOCK_BARS_URL)
    text = f"{ei.value!s} {ei.value!r} {c!r} {creds()!r} {creds()!s}"
    assert FAKE_KEY_ID not in text
    assert FAKE_SECRET not in text
    assert ei.value.status == 403
    assert "forbidden" in str(ei.value)


def test_non_retryable_status_is_not_retried() -> None:
    n = 0

    def handler(_r: httpx2.Request) -> httpx2.Response:
        nonlocal n
        n += 1
        return httpx2.Response(400, json={"message": "bad"})

    c, sleeps = _client(handler)
    with pytest.raises(AlpacaHTTPError):
        c.get_json(STOCK_BARS_URL)
    assert n == 1
    assert sleeps == []


def test_429_honours_retry_after_then_succeeds() -> None:
    responses = [
        httpx2.Response(429, headers={"Retry-After": "7"}),
        httpx2.Response(200, json={"ok": True}),
    ]
    c, sleeps = _client(lambda _r: responses.pop(0))
    assert c.get_json(STOCK_BARS_URL) == {"ok": True}
    assert sleeps == [7.0]
    assert c.request_count == 2


def test_429_uses_rate_limit_reset_header() -> None:
    responses = [
        httpx2.Response(429, headers={"X-RateLimit-Reset": "1010"}),
        httpx2.Response(200, json={}),
    ]
    c, sleeps = _client(lambda _r: responses.pop(0), wall_clock=lambda: 1000.0)
    c.get_json(STOCK_BARS_URL)
    assert sleeps == [10.0]


def test_5xx_backs_off_exponentially_and_gives_up() -> None:
    c, sleeps = _client(lambda _r: httpx2.Response(503), max_retries=3)
    with pytest.raises(AlpacaHTTPError, match="retries exhausted"):
        c.get_json(STOCK_BARS_URL)
    assert sleeps == [1.0, 2.0, 4.0]
    assert c.request_count == 4


def test_transport_errors_are_retried() -> None:
    state = {"n": 0}

    def handler(r: httpx2.Request) -> httpx2.Response:
        state["n"] += 1
        if state["n"] == 1:
            raise httpx2.ConnectError("boom", request=r)
        return httpx2.Response(200, json={})

    c, sleeps = _client(handler)
    assert c.get_json(STOCK_BARS_URL) == {}
    assert len(sleeps) == 1


def test_request_budget_stops_before_sending() -> None:
    calls: list[int] = []

    def handler(_r: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        return httpx2.Response(200, json={})

    c, _ = _client(handler, max_requests=2)
    c.get_json(STOCK_BARS_URL)
    c.get_json(STOCK_BARS_URL)
    with pytest.raises(RequestBudgetExceeded):
        c.get_json(STOCK_BARS_URL)
    assert len(calls) == 2


def test_retries_count_against_the_budget() -> None:
    c, _ = _client(lambda _r: httpx2.Response(503), max_requests=2)
    with pytest.raises(RequestBudgetExceeded):
        c.get_json(STOCK_BARS_URL)
    assert c.request_count == 2


def test_rate_limiter_waits_when_bucket_is_empty() -> None:
    now = [0.0]
    sleeps: list[float] = []

    def sleep(s: float) -> None:
        sleeps.append(s)
        now[0] += s

    rl = RateLimiter(3, monotonic=lambda: now[0], sleep=sleep)
    for _ in range(3):
        rl.acquire()
    assert sleeps == []
    rl.acquire()
    assert sleeps == [pytest.approx(20.0)]


def test_rate_limiter_drain_forces_a_wait() -> None:
    now = [0.0]
    sleeps: list[float] = []

    def sleep(s: float) -> None:
        sleeps.append(s)
        now[0] += s

    rl = RateLimiter(60, monotonic=lambda: now[0], sleep=sleep)
    rl.drain()
    rl.acquire()
    assert sleeps == [pytest.approx(1.0)]


def test_non_json_success_body_is_an_error() -> None:
    c, _ = _client(lambda _r: httpx2.Response(200, text="<html>"))
    with pytest.raises(AlpacaHTTPError, match="not JSON"):
        c.get_json(STOCK_BARS_URL)


def test_retry_after_longer_than_cap_stops_instead_of_retrying_early() -> None:
    calls: list[int] = []

    def handler(_r: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        return httpx2.Response(429, headers={"Retry-After": "600"})

    c, sleeps = _client(handler)
    with pytest.raises(AlpacaHTTPError, match="wait 600s"):
        c.get_json(STOCK_BARS_URL)
    assert calls == [1]
    assert sleeps == []


def test_unexpected_request_errors_never_echo_header_values() -> None:
    bad = AlpacaCredentials(key_id=SecretStr("k\u00e9y-SECRETPART"), secret_key=SecretStr("s"))
    c = ReadOnlyAlpacaClient(
        bad,
        transport=httpx2.MockTransport(lambda _r: httpx2.Response(200, json={})),
        limiter=RateLimiter(10_000, sleep=lambda _s: None),
    )
    with pytest.raises(AlpacaHTTPError) as ei:
        c.get_json(STOCK_BARS_URL)
    assert "SECRETPART" not in str(ei.value)
    assert ei.value.__cause__ is None
