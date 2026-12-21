"""Tests for the paper-only mode assertion (CLAUDE.md hard rules 1 and 2)."""

from __future__ import annotations

import os

import pytest

from kestrel_core.config import (
    PAPER_BROKER_BASE_URL,
    ModeAssertionError,
    SecretRef,
    Settings,
    TradingMode,
    load_settings,
)

# The live Alpaca trading host, used ONLY as a rejection fixture.
LIVE_HOST_FIXTURE = "api." + "alpaca.markets"
FAKE_SECRET_VALUE = "PKTESTVALUE0123456789XYZ"  # shaped like a key id; not a real key


@pytest.fixture(autouse=True)
def _paper_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start every test from a clean env with the explicit paper mode set."""
    for key in list(os.environ):
        if key.startswith("KESTREL_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("KESTREL_MODE", "paper")


def test_unset_mode_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KESTREL_MODE")
    with pytest.raises(ModeAssertionError):
        load_settings()


def test_unset_mode_refused_on_direct_construction(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KESTREL_MODE")
    with pytest.raises(ValueError, match="mode"):
        Settings()


def test_explicit_paper_mode_accepted_with_paper_defaults() -> None:
    s = load_settings()
    assert s.mode is TradingMode.PAPER
    assert s.broker_base_url == PAPER_BROKER_BASE_URL
    assert s.alpaca_key_id_secret.name == "alpaca-paper-key-id"
    assert s.alpaca_secret_key_secret.name == "alpaca-paper-secret-key"


def test_live_is_not_a_mode() -> None:
    assert [m.value for m in TradingMode] == ["paper"]


@pytest.mark.parametrize("value", ["live", "LIVE", "Live", "prod", "", "paper ", "real"])
def test_non_paper_mode_refused(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("KESTREL_MODE", value)
    with pytest.raises(ModeAssertionError):
        load_settings()


@pytest.mark.parametrize(
    "url",
    [
        f"https://{LIVE_HOST_FIXTURE}",
        f"https://{LIVE_HOST_FIXTURE}/",
        "http://paper-api.alpaca.markets",
        "https://paper-api.alpaca.markets.evil.example",
        "https://paper-api.alpaca.markets:8443",
        "https://user:pw@paper-api.alpaca.markets",
        "https://paper-api.alpaca.markets/v2?x=1",
        "https://localhost",
        "",
    ],
)
def test_non_paper_broker_url_refused(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setenv("KESTREL_BROKER_BASE_URL", url)
    with pytest.raises(ModeAssertionError) as info:
        load_settings()
    if "user:pw" in url:
        assert "pw@" not in str(info.value)


def test_paper_url_with_trailing_slash_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KESTREL_BROKER_BASE_URL", PAPER_BROKER_BASE_URL + "/")
    assert load_settings().mode is TradingMode.PAPER


def test_non_paper_secret_name_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KESTREL_ALPACA_KEY_ID_SECRET__NAME", "alpaca-live-key-id")
    with pytest.raises(ModeAssertionError, match="-paper-"):
        load_settings()


def test_direct_construction_also_asserts() -> None:
    with pytest.raises(ModeAssertionError):
        Settings(mode=TradingMode.PAPER, broker_base_url=f"https://{LIVE_HOST_FIXTURE}")


def test_secret_value_in_name_field_is_rejected_and_not_echoed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KESTREL_ALPACA_SECRET_KEY_SECRET__NAME", FAKE_SECRET_VALUE)
    with pytest.raises(ModeAssertionError) as info:
        load_settings()
    assert FAKE_SECRET_VALUE not in str(info.value)
    assert FAKE_SECRET_VALUE not in repr(info.value)


def test_unknown_setting_is_rejected() -> None:
    with pytest.raises(ValueError, match="Extra inputs"):
        Settings(alpaca_secret_key="x")  # type: ignore[call-arg]


def test_settings_hold_names_only() -> None:
    dumped = load_settings().model_dump()
    assert dumped["alpaca_key_id_secret"] == {"name": "alpaca-paper-key-id", "version": "latest"}
    assert dumped["alpaca_secret_key_secret"] == {
        "name": "alpaca-paper-secret-key",
        "version": "latest",
    }


def test_settings_are_frozen() -> None:
    s = load_settings()
    with pytest.raises(ValueError, match="frozen"):
        s.broker_base_url = f"https://{LIVE_HOST_FIXTURE}"  # type: ignore[misc]


def test_secret_ref_resource_path() -> None:
    ref = SecretRef(name="alpaca-paper-key-id")
    assert ref.resource_path("my-proj-123") == (
        "projects/my-proj-123/secrets/alpaca-paper-key-id/versions/latest"
    )
