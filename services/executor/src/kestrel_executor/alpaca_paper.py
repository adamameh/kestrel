"""AlpacaPaperAdapter: read-only BrokerAdapter for the Alpaca PAPER account.

Rules enforced here:
* Construction re-checks the settings: mode must be ``paper`` and the base URL the
  paper host (``assert_mode_consistent``). There is no other mode before Phase 11.
* Requests are GET only, to one allowlisted path on the paper host (account). No
  order or position endpoint is named here (the Phase 3 guard forbids it); those
  reads and all order methods are Phase 8 (owner, 2026-12-21).
* Keys live in ``SecretStr`` and only enter request headers. Errors carry path and
  status only; httpx2 exceptions are not chained.
* Any malformed or missing field raises ``BrokerDataError`` (fail safe: ambiguity).

Response field names follow Alpaca's documented v2 objects; the fixtures in tests
are hand-written from those names and have NOT been checked against a live paper
response yet (see docs/DECISIONS.md).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Final

import httpx2
from pydantic import SecretStr, ValidationError

from kestrel_core.broker import AccountSnapshot, BrokerDataError
from kestrel_core.config import (
    PAPER_BROKER_BASE_URL,
    PAPER_BROKER_HOST,
    ModeAssertionError,
    Settings,
    TradingMode,
    assert_mode_consistent,
)

__all__ = ["READ_PATHS", "AlpacaPaperAdapter", "PaperCredentials"]

READ_PATHS: Final = frozenset({"/v2/account"})


@dataclass(frozen=True)
class PaperCredentials:
    key_id: SecretStr
    secret_key: SecretStr


def _dec(obj: Mapping[str, Any], key: str) -> Decimal:
    raw = obj.get(key)
    if not isinstance(raw, str | int):
        raise BrokerDataError(f"field {key!r} missing or not a number")
    try:
        v = Decimal(str(raw))
    except InvalidOperation:
        raise BrokerDataError(f"field {key!r} is not a number") from None
    if not v.is_finite():
        raise BrokerDataError(f"field {key!r} is not finite")
    return v


def _str(obj: Mapping[str, Any], key: str) -> str:
    raw = obj.get(key)
    if not isinstance(raw, str) or not raw:
        raise BrokerDataError(f"field {key!r} missing or not a string")
    return raw


class AlpacaPaperAdapter:
    def __init__(
        self,
        settings: Settings,
        credentials: PaperCredentials,
        *,
        transport: httpx2.BaseTransport | None = None,
        timeout: float = 10.0,
    ) -> None:
        assert_mode_consistent(settings)
        if settings.mode is not TradingMode.PAPER or settings.broker_base_url.rstrip("/") != (
            PAPER_BROKER_BASE_URL
        ):
            raise ModeAssertionError("AlpacaPaperAdapter runs only in paper mode on the paper host")
        self._creds = credentials
        self._client = httpx2.Client(
            base_url=PAPER_BROKER_BASE_URL,
            transport=transport,
            timeout=timeout,
            follow_redirects=False,
        )

    def __repr__(self) -> str:
        return f"AlpacaPaperAdapter(host={PAPER_BROKER_HOST})"

    def close(self) -> None:
        self._client.close()

    def _get(self, path: str, params: Mapping[str, str] | None = None) -> Any:
        if path not in READ_PATHS:
            raise BrokerDataError(f"path {path!r} is not on the read allowlist")
        headers = {
            "APCA-API-KEY-ID": self._creds.key_id.get_secret_value(),
            "APCA-API-SECRET-KEY": self._creds.secret_key.get_secret_value(),
        }
        try:
            resp = self._client.get(path, params=dict(params or {}), headers=headers)
        except Exception as exc:  # noqa: BLE001 - never chain; report type only
            raise BrokerDataError(f"GET {path} failed ({type(exc).__name__})") from None
        if resp.status_code != 200:
            raise BrokerDataError(f"GET {path} returned HTTP {resp.status_code}")
        try:
            return resp.json()
        except ValueError:
            raise BrokerDataError(f"GET {path} returned non-JSON") from None

    def get_account(self) -> AccountSnapshot:
        a = self._get("/v2/account")
        if not isinstance(a, dict):
            raise BrokerDataError("account is not an object")
        blocked = a.get("trading_blocked")
        if not isinstance(blocked, bool):
            raise BrokerDataError("field 'trading_blocked' missing or not a bool")
        try:
            return AccountSnapshot(
                equity=_dec(a, "equity"),
                cash=_dec(a, "cash"),
                buying_power=_dec(a, "buying_power"),
                status=_str(a, "status"),
                trading_blocked=blocked,
            )
        except ValidationError as exc:
            raise BrokerDataError(f"account invalid ({exc.error_count()} errors)") from None
