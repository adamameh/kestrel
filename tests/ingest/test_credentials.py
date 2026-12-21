"""Secret loading: data names only by default, values never in messages or reprs."""

from __future__ import annotations

import re

import pytest

from kestrel_core.config import SecretRef
from kestrel_ingest.credentials import SecretLoadError, load_data_credentials, load_pair

KEY = "PKFAKEKEYFORTESTS0001"
SECRET = "fakeSecretForTests/ABCDEFGHIJKLMNOPQRSTUV"


def accessor_for(values: dict[str, bytes], calls: list[str]):  # type: ignore[no-untyped-def]
    def access(resource: str) -> bytes:
        calls.append(resource)
        return values[resource.split("/")[3]]

    return access


def test_loads_data_pair_by_resource_name() -> None:
    calls: list[str] = []
    values = {
        "alpaca-data-key-id": KEY.encode(),
        "alpaca-data-secret-key": f" {SECRET}\n".encode(),
    }
    acc = accessor_for(values, calls)
    c = load_data_credentials("proj-123456", accessor=acc)
    assert calls == [
        "projects/proj-123456/secrets/alpaca-data-key-id/versions/latest",
        "projects/proj-123456/secrets/alpaca-data-secret-key/versions/latest",
    ]
    assert c.key_id.get_secret_value() == KEY
    assert c.secret_key.get_secret_value() == SECRET  # stripped
    assert KEY not in repr(c)
    assert SECRET not in repr(c)
    assert SECRET not in str(c)


def test_trading_pair_is_refused_by_default_before_any_read() -> None:
    calls: list[str] = []
    with pytest.raises(SecretLoadError, match="not allowed"):
        load_pair(
            "proj-123456",
            SecretRef(name="alpaca-paper-key-id"),
            SecretRef(name="alpaca-paper-secret-key"),
            accessor=accessor_for({}, calls),
        )
    assert calls == []


def test_explicit_pattern_allows_the_operator_check() -> None:
    calls: list[str] = []
    acc = accessor_for({"alpaca-paper-key-id": b"k", "alpaca-paper-secret-key": b"s"}, calls)
    c = load_pair(
        "proj-123456",
        SecretRef(name="alpaca-paper-key-id"),
        SecretRef(name="alpaca-paper-secret-key"),
        accessor=acc,
        allowed=re.compile(r"^alpaca-paper-"),
    )
    assert c.key_id.get_secret_value() == "k"


def test_accessor_failure_message_names_secret_only() -> None:
    def boom(_resource: str) -> bytes:
        raise PermissionError(f"denied; payload was {SECRET}")

    with pytest.raises(SecretLoadError) as ei:
        load_data_credentials("proj-123456", accessor=boom)
    msg = str(ei.value)
    assert "alpaca-data-key-id" in msg
    assert "PermissionError" in msg
    assert SECRET not in msg
    assert ei.value.__cause__ is None
    assert ei.value.__suppress_context__


@pytest.mark.parametrize("payload", [b"", b"  \n", b"\xff\xfe", "k\u00e9y".encode(), b"a\x00b"])
def test_empty_or_binary_secret_is_rejected(payload: bytes) -> None:
    with pytest.raises(SecretLoadError):
        load_data_credentials("proj-123456", accessor=lambda _r: payload)
