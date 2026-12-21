"""AlpacaPaperAdapter: read-only, paper host only, strict parsing. No network.

Response fixtures are hand-written from Alpaca's documented v2 field names and are
not yet checked against a real paper response.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from kestrel_core.broker import BrokerAdapter, BrokerDataError
from kestrel_core.config import ModeAssertionError, Settings, TradingMode
from kestrel_executor.alpaca_paper import READ_PATHS, AlpacaPaperAdapter, PaperCredentials

ROOT = Path(__file__).resolve().parents[2]
EXECUTOR = ROOT / "services/executor/src/kestrel_executor"
CORE_BROKER = ROOT / "packages/kestrel_core/src/kestrel_core/broker.py"
KEY_ID, SECRET = "PKFAKEKEYID0000", "fakeSecretValue0000fake"

ACCOUNT = {
    "equity": "100000.12", "cash": "50000", "buying_power": "200000",
    "status": "ACTIVE", "trading_blocked": False,
}  # fmt: skip


def _settings() -> Settings:
    return Settings(mode=TradingMode.PAPER)


def _creds() -> PaperCredentials:
    return PaperCredentials(SecretStr(KEY_ID), SecretStr(SECRET))


def _adapter(
    routes: dict[str, Any] | None = None,
    status: int = 200,
    seen: list[httpx2.Request] | None = None,
) -> AlpacaPaperAdapter:
    data = routes or {"/v2/account": ACCOUNT}

    def handler(req: httpx2.Request) -> httpx2.Response:
        if seen is not None:
            seen.append(req)
        if status != 200:
            return httpx2.Response(status, text='{"message":"forbidden"}')
        return httpx2.Response(200, text=json.dumps(data[req.url.path]))

    return AlpacaPaperAdapter(_settings(), _creds(), transport=httpx2.MockTransport(handler))


def test_satisfies_protocol() -> None:
    a: BrokerAdapter = _adapter()
    assert a.get_account().equity > 0


def test_account_parsed_with_decimals() -> None:
    acc = _adapter().get_account()
    assert str(acc.equity) == "100000.12"
    assert acc.trading_blocked is False


def test_only_get_to_paper_host_with_key_headers() -> None:
    seen: list[httpx2.Request] = []
    a = _adapter(seen=seen)
    a.get_account()
    assert {r.method for r in seen} == {"GET"}
    assert {r.url.host for r in seen} == {"paper-api.alpaca.markets"}
    assert {r.url.path for r in seen} == READ_PATHS
    assert all(r.headers["APCA-API-KEY-ID"] == KEY_ID for r in seen)
    assert KEY_ID not in repr(a)
    assert SECRET not in repr(a)


def test_disallowed_path_refused_before_send() -> None:
    seen: list[httpx2.Request] = []
    a = _adapter(seen=seen)
    with pytest.raises(BrokerDataError, match="allowlist"):
        a._get("/v2/clock")
    assert seen == []


def test_http_error_carries_status_only() -> None:
    with pytest.raises(BrokerDataError) as ei:
        _adapter(status=403).get_account()
    assert str(ei.value) == "GET /v2/account returned HTTP 403"


def test_transport_error_not_chained() -> None:
    def boom(req: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError(f"fail {req.headers.get('APCA-API-SECRET-KEY')}")

    a = AlpacaPaperAdapter(_settings(), _creds(), transport=httpx2.MockTransport(boom))
    with pytest.raises(BrokerDataError) as ei:
        a.get_account()
    assert SECRET not in str(ei.value)
    assert ei.value.__cause__ is None
    assert ei.value.__suppress_context__


@pytest.mark.parametrize(
    "bad",
    [
        {**ACCOUNT, "equity": None},
        {**ACCOUNT, "equity": "abc"},
        {**ACCOUNT, "equity": "NaN"},
        {**ACCOUNT, "trading_blocked": "false"},
        {**ACCOUNT, "buying_power": "-1"},
        [],
    ],
)
def test_malformed_account_fails_safe(bad: Any) -> None:
    with pytest.raises(BrokerDataError):
        _adapter({"/v2/account": bad}).get_account()


def test_refuses_settings_that_skipped_validation() -> None:
    forged = Settings.model_construct(
        mode=TradingMode.PAPER, broker_base_url="https://example.invalid"
    )
    with pytest.raises(ModeAssertionError):
        AlpacaPaperAdapter(forged, _creds())


# ------------------------------------------------------------------ static guards

WRITE_CALLS = {"post", "put", "patch", "delete", "request", "send", "stream"}


def test_executor_package_makes_no_write_calls() -> None:
    for p in EXECUTOR.glob("*.py"):
        for node in ast.walk(ast.parse(p.read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in WRITE_CALLS, f"{p.name}:{node.lineno}"


def test_broker_protocol_is_read_only() -> None:
    tree = ast.parse(CORE_BROKER.read_text())
    proto = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BrokerAdapter")
    methods = {n.name for n in proto.body if isinstance(n, ast.FunctionDef)}
    assert methods == {"get_account"}


def test_adapter_has_no_order_methods() -> None:
    public = {m for m in dir(AlpacaPaperAdapter) if not m.startswith("_")}
    assert public == {"close", "get_account"}
