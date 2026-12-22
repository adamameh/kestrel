"""Operator key-check script and the ingest CLI's offline commands."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx2
import pytest

from kestrel_ingest.alpaca_http import DisallowedRequest, ReadOnlyAlpacaClient
from kestrel_ingest.cli import main

ROOT = Path(__file__).resolve().parents[2]
KEYS = {
    "alpaca-paper-key-id": b"PKFAKEPAPERKEY000001",
    "alpaca-paper-secret-key": b"fakePaperSecret/abcdefghijklmnopqrstuv",
    "alpaca-data-key-id": b"PKFAKEDATAKEY0000002",
    "alpaca-data-secret-key": b"fakeDataSecret/abcdefghijklmnopqrstuvw",
}
ACCOUNTS = {
    "PKFAKEPAPERKEY000001": {"account_number": "PA3EXAMPLE1111", "status": "ACTIVE"},
    "PKFAKEDATAKEY0000002": {"account_number": "PA3EXAMPLE2222", "status": "ACTIVE"},
}


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "check_alpaca_keys", ROOT / "scripts/check_alpaca_keys.py"
    )
    assert spec
    assert spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _accessor(resource: str) -> bytes:
    return KEYS[resource.split("/")[3]]


def test_key_check_prints_last4_and_status_only() -> None:
    mod = _load_script()
    seen: list[httpx2.Request] = []

    def handler(r: httpx2.Request) -> httpx2.Response:
        seen.append(r)
        return httpx2.Response(200, json=ACCOUNTS[r.headers["APCA-API-KEY-ID"]])

    def factory(creds: Any, **kw: Any) -> ReadOnlyAlpacaClient:
        return ReadOnlyAlpacaClient(creds, transport=httpx2.MockTransport(handler), **kw)

    lines: list[str] = []
    rc = mod.check_pairs(
        "proj-123456", accessor=_accessor, client_factory=factory, out=lines.append
    )
    assert rc == 0
    assert lines == [
        "alpaca-paper: paper account ...1111 status=ACTIVE",
        "alpaca-data: paper account ...2222 status=ACTIVE",
    ]
    out = "\n".join(lines)
    for v in KEYS.values():
        assert v.decode() not in out
    assert "PA3EXAMPLE" not in out
    assert [(r.method, r.url.host, r.url.path) for r in seen] == [
        ("GET", "paper-api.alpaca.markets", "/v2/account")
    ] * 2


def test_key_check_allowlist_is_account_only() -> None:
    mod = _load_script()
    assert frozenset({("paper-api.alpaca.markets", "/v2/account")}) == mod.ACCOUNT_ONLY
    c = ReadOnlyAlpacaClient(
        mod.load_pair(
            "p-123456",
            mod.PAIRS[0][1],
            mod.PAIRS[0][2],
            accessor=_accessor,
            allowed=mod.PAIR_NAMES,
        ),
        allowed=mod.ACCOUNT_ONLY,
        transport=httpx2.MockTransport(lambda _r: httpx2.Response(200, json={})),
    )
    with pytest.raises(DisallowedRequest):
        c.get_json("https://paper-api.alpaca.markets/v2/orders")


def test_key_check_reports_failures_without_secrets() -> None:
    mod = _load_script()

    def handler(_r: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(401, json={"message": "unauthorized"})

    def factory(creds: Any, **kw: Any) -> ReadOnlyAlpacaClient:
        return ReadOnlyAlpacaClient(creds, transport=httpx2.MockTransport(handler), **kw)

    lines: list[str] = []
    rc = mod.check_pairs(
        "proj-123456", accessor=_accessor, client_factory=factory, out=lines.append
    )
    assert rc == 1
    assert all("FAILED" in x and "401" in x for x in lines)
    for v in KEYS.values():
        assert v.decode() not in "\n".join(lines)


def test_cli_sync_command_never_deletes(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    assert main(["sync-command", "--root", str(tmp_path), "--project", "proj-123456"]) == 0
    out = capsys.readouterr().out
    assert "gcloud storage rsync --recursive" in out
    assert "gs://proj-123456-kestrel-research-lake/lake" in out
    assert "--delete" not in out


def test_cli_estimate_is_offline(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    rc = main(["estimate", "--root", str(tmp_path), "--start", "2016-01-01", "--end", "2016-12-31"])
    assert rc == 0
    # 4 symbols x 26 pages + 1 calendar + 2 corporate-actions years (45-day lookahead).
    assert "upper-bound requests: 107" in capsys.readouterr().out


def test_cli_download_refuses_over_cap_before_loading_keys(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_keys(*_a: Any, **_k: Any) -> None:
        raise AssertionError("keys must not be loaded when the plan is over the cap")

    monkeypatch.setattr("kestrel_ingest.cli._client", no_keys)
    rc = main(["download", "--root", str(tmp_path), "--end", "2025-06-17",
               "--max-requests", "900"])  # fmt: skip
    assert rc == 2
    assert "refusing" in capsys.readouterr().out


def test_cli_network_commands_require_paper_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    from kestrel_core.config import ModeAssertionError  # noqa: PLC0415

    monkeypatch.delenv("KESTREL_MODE", raising=False)
    with pytest.raises(ModeAssertionError):
        main(["probe"])


def test_script_module_not_left_in_sys_modules() -> None:
    _load_script()
    assert "check_alpaca_keys" not in sys.modules


def test_cli_sync_command_refuses_a_lake_holding_holdout_data(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """Phase 4E: the research bucket never receives holdout rows again."""
    from tests.validation.gate_world import write_lake  # noqa: PLC0415

    write_lake(tmp_path, seed=1, drift=lambda _d: 0.0, holdout_drift=0.0)
    assert main(["sync-command", "--root", str(tmp_path), "--project", "proj-123456"]) == 2
    out = capsys.readouterr().out
    assert "REFUSED" in out
    assert "gcloud" not in out


def test_cli_sync_command_refuses_full_range_metadata(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    (tmp_path / "manifest.json").write_text("{}")
    assert main(["sync-command", "--root", str(tmp_path), "--project", "proj-123456"]) == 2
    assert "REFUSED" in capsys.readouterr().out
