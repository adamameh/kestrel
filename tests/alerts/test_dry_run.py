"""The dry-run script renders every alert kind from fixtures with no network."""

from __future__ import annotations

import socket

import pytest
from scripts import alerts_dry_run


def test_dry_run_renders_all_kinds_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_net(*_a: object, **_k: object) -> None:
        raise AssertionError("dry run touched the network")

    monkeypatch.setattr(socket, "create_connection", no_net)
    monkeypatch.setattr(socket.socket, "connect", no_net)
    out = alerts_dry_run.render()
    assert out.startswith("=== DRY RUN: fixture data only.")
    for s in ("BUY QQQ", "BLOCKED XLE", "PAPER_FILLED at $520.26", "EXIT QQQ", "paper digest"):
        assert s in out
    assert "EXIT QQQ | fixture-orb | ALERT_ONLY | 2026-12-21 14:12:00 EST" in out
    assert "promotion: not eligible" in out
    assert "ELIGIBLE for review" not in out
