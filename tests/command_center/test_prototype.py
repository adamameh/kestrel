"""Tests for the local Command Center prototype: demo data, safety headers, loopback."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from kestrel_command_center import __main__ as launcher
from kestrel_command_center.app import STATIC_DIR, app
from kestrel_command_center.demo_data import (
    ASSUMED_NOTE,
    DEMO_LABEL,
    SAMPLE_BANNER,
    SAMPLE_SYMBOLS,
    SAMPLE_TIMEFRAMES,
    demo_agents,
    demo_overview,
    sample_candles,
)

client = TestClient(app)


def test_overview_is_labelled_demo_and_pre_launch() -> None:
    ov = demo_overview()
    assert ov["demo"] is True
    assert ov["label"] == DEMO_LABEL == "DEMO DATA"
    assert ov["state"] == "pre-launch"


def test_overview_shows_assumptions_not_activity() -> None:
    k = demo_overview()["kpis"]
    assert k["equity"] == {"value": 100_000.0, "note": ASSUMED_NOTE}
    assert k["buying_power"] == {"value": 200_000.0, "note": ASSUMED_NOTE}
    assert "not connected" in ASSUMED_NOTE
    assert k["todays_pnl"]["value"] == 0.0
    assert k["open_positions"]["value"] == 0


def test_overview_has_no_history_positions_or_orders() -> None:
    ov = demo_overview()
    assert ov["equity_curve"] == []
    assert ov["positions"] == []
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


@pytest.mark.parametrize("symbol", SAMPLE_SYMBOLS)
@pytest.mark.parametrize("timeframe", list(SAMPLE_TIMEFRAMES))
def test_sample_candles_valid_and_labelled(symbol: str, timeframe: str) -> None:
    data = sample_candles(symbol, timeframe)
    assert data["demo"] is True
    assert data["sample"] is True
    assert data["banner"] == SAMPLE_BANNER == "SAMPLE CANDLES, NOT MARKET DATA"
    candles = data["candles"]
    assert len(candles) == 120
    assert candles[0]["o"] == 100.0  # every symbol starts at 100, unlike any real price
    for c in candles:
        assert c["l"] <= min(c["o"], c["c"]) <= max(c["o"], c["c"]) <= c["h"]
        assert c["l"] > 0
        assert c["t"].endswith("Z")


def test_sample_candles_deterministic() -> None:
    assert sample_candles("SPY", "1h") == sample_candles("SPY", "1h")
    assert sample_candles("SPY", "1h") != sample_candles("QQQ", "1h")


def test_sample_candles_reject_unknown_inputs() -> None:
    with pytest.raises(ValueError, match="symbol"):
        sample_candles("AAPL", "1D")
    with pytest.raises(ValueError, match="timeframe"):
        sample_candles("SPY", "1w")


def test_candles_endpoint() -> None:
    r = client.get("/api/demo/candles", params={"symbol": "NVDA", "timeframe": "15m"})
    assert r.status_code == 200
    body = r.json()
    assert body["sample"] is True
    assert (body["symbol"], body["timeframe"]) == ("NVDA", "15m")
    assert client.get("/api/demo/candles", params={"symbol": "TSLA"}).status_code == 422
    assert client.get("/api/demo/candles", params={"timeframe": "1y"}).status_code == 422


def test_stocks_tab_shows_sample_banner() -> None:
    assert SAMPLE_BANNER in _static_text()["index.html"]


def test_agents_are_honestly_not_built() -> None:
    data = demo_agents()
    assert data["demo"] is True
    assert data["kill_switch"] == {"global": None, "note": "n/a (built in Phase 1)"}
    phases = {t["name"]: t["phase"] for t in data["teams"]}
    assert phases == {"Research": 5, "Web/Dashboard": 6, "Trading": 8, "Opportunities": 10}
    for t in data["teams"]:
        assert t["status"] == "Not built yet"
        assert t["budget_used"] is None
        assert t["last_action"] == "none"


def test_agents_endpoint() -> None:
    r = client.get("/api/demo/agents")
    assert r.status_code == 200
    assert len(r.json()["teams"]) == 4
