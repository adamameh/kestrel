"""Static guards: ingest uses only a market-data client and the data keys.

The alpaca-data-* account can still place paper orders with its keys, so the
guard is in the code: no trading SDK, no order/position/account endpoint, no
trading-key secret names, and the executor package is never imported.
"""

from __future__ import annotations

import ast
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
INGEST = ROOT / "services/ingest/src/kestrel_ingest"
SCRIPTS = ROOT / "scripts"

FORBIDDEN_IMPORTS = {"alpaca", "alpaca_trade_api", "kestrel_executor", "requests", "urllib3"}
TRADING_ENDPOINT = re.compile(
    r"/v2/(orders|positions|account|watchlists|options|assets)|/v1/trading", re.IGNORECASE
)
ORDER_ENDPOINT = re.compile(r"/v2/(orders|positions)|/v1/trading", re.IGNORECASE)


def _imports(path: Path) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.add(node.module)
    return out


def _py(d: Path) -> list[Path]:
    files = sorted(d.rglob("*.py"))
    assert files, f"no python files under {d}"
    return files


def test_ingest_never_imports_a_trading_client() -> None:
    for p in _py(INGEST):
        bad = {m for m in _imports(p) if m.split(".")[0] in FORBIDDEN_IMPORTS}
        assert bad == set(), f"{p.name} imports {bad}"


def test_no_trading_sdk_installed() -> None:
    # alpaca-py / alpaca-trade-api are not dependencies at all.
    assert importlib.util.find_spec("alpaca") is None
    assert importlib.util.find_spec("alpaca_trade_api") is None


def test_importing_ingest_loads_no_trading_module() -> None:
    code = (
        "import sys, kestrel_ingest.cli, kestrel_ingest.downloader, kestrel_ingest.quality;"
        "bad=[m for m in sys.modules if m.split('.')[0] in "
        "('alpaca','alpaca_trade_api','kestrel_executor')];"
        "print(','.join(bad)); sys.exit(1 if bad else 0)"
    )
    res = subprocess.run(  # noqa: S603 - fixed argv
        [sys.executable, "-c", code], capture_output=True, text=True, check=False, timeout=60
    )
    assert res.returncode == 0, res.stdout + res.stderr


def test_ingest_has_no_trading_endpoints_or_trading_key_names() -> None:
    for p in _py(INGEST):
        text = p.read_text()
        assert not TRADING_ENDPOINT.search(text), f"{p.name} names a trading endpoint"
        assert "alpaca-paper-" not in text, f"{p.name} names the trading key secrets"


def test_scripts_have_no_order_endpoints() -> None:
    for p in _py(SCRIPTS):
        assert not ORDER_ENDPOINT.search(p.read_text()), f"{p.name} names an order endpoint"


def test_no_order_endpoints_anywhere_in_shipped_code() -> None:
    for d in (ROOT / "packages", ROOT / "services"):
        for p in d.rglob("*.py"):
            if ".venv" in p.parts:
                continue
            assert not ORDER_ENDPOINT.search(p.read_text()), f"{p} names an order endpoint"


def test_ingest_never_widens_the_secret_name_pattern() -> None:
    # Only the operator script may pass allowed=... to load_pair.
    for p in _py(INGEST):
        for node in ast.walk(ast.parse(p.read_text())):
            if isinstance(node, ast.Call):
                fn = node.func
                name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", "")
                if name == "load_pair":
                    assert all(k.arg != "allowed" for k in node.keywords), p.name
