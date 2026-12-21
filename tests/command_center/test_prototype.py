"""Tests for the local Command Center prototype: demo data, safety headers, loopback."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kestrel_command_center import __main__ as launcher
from kestrel_command_center.app import STATIC_DIR, app
from kestrel_command_center.demo_data import DEMO_LABEL, demo_equity_curve, demo_overview

client = TestClient(app)


def test_demo_data_is_deterministic_and_labelled() -> None:
    assert demo_equity_curve() == demo_equity_curve()
    ov = demo_overview()
    assert ov["demo"] is True
    assert ov["label"] == DEMO_LABEL == "DEMO DATA"


def test_kpis_consistent_with_curve_and_tables() -> None:
    ov = demo_overview()
    curve = ov["equity_curve"]
    k = ov["kpis"]
    assert k["equity"] == curve[-1]["equity"]
    assert k["todays_pnl"] == round(curve[-1]["equity"] - curve[-2]["equity"], 2)
    assert k["open_positions"] == len(ov["positions"]) == 0
    assert ov["orders"] == []


def test_overview_endpoint_marks_demo() -> None:
    r = client.get("/api/demo/overview")
    assert r.status_code == 200
    assert r.json()["demo"] is True


def test_index_served_with_security_headers() -> None:
    r = client.get("/")
    assert r.status_code == 200
    csp = r.headers["content-security-policy"]
    assert "default-src 'self'" in csp
    assert "script-src 'self'" in csp
    assert "frame-ancestors 'none'" in csp
    assert r.headers["x-content-type-options"] == "nosniff"


def test_no_action_endpoints() -> None:
    """Display only: every route is GET (plus HEAD for static files)."""
    for route in app.routes:
        methods = getattr(route, "methods", None) or set()
        assert methods <= {"GET", "HEAD"}, route
    assert client.post("/api/demo/overview").status_code == 405


def test_loopback_only() -> None:
    assert launcher.HOST == "127.0.0.1"
    launcher.assert_loopback("127.0.0.1")
    for bad in ("0.0.0.0", "::", "localhost", "192.168.1.5"):  # noqa: S104 - rejection fixtures
        with pytest.raises(SystemExit):
            launcher.assert_loopback(bad)


def _static_text() -> dict[str, str]:
    return {p.name: p.read_text() for p in Path(STATIC_DIR).iterdir() if p.is_file()}


def test_static_never_uses_html_injection_sinks() -> None:
    sinks = re.compile(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|eval\(")
    for name, text in _static_text().items():
        assert not sinks.search(text), name


def test_static_makes_no_external_requests() -> None:
    for name, text in _static_text().items():
        assert not re.search(r"(https?:)?//[a-z0-9.-]+\.[a-z]{2,}", text, re.IGNORECASE), name


def test_every_panel_has_demo_label() -> None:
    html = _static_text()["index.html"]
    cards = len(re.findall(r'class="card[ "]', html))
    assert cards > 0
    assert html.count("DEMO DATA") >= cards + 1  # every card plus the header


def test_no_trade_or_spend_controls() -> None:
    html = _static_text()["index.html"].lower()
    for word in ("buy", "sell", "submit", "order now", "<form", "<input"):
        assert word not in html.replace("buying power", ""), word
