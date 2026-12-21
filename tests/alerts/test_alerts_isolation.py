"""Static guards: kestrel_alerts calls no LLM, has no order path, talks only to Slack."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "packages/kestrel_alerts/src/kestrel_alerts"
FORBIDDEN_IMPORTS = {
    "anthropic", "openai", "kestrel_agents", "alpaca", "alpaca_trade_api",
    "requests", "urllib3", "httpx", "aiohttp", "socket", "smtplib", "kestrel_executor",
}  # fmt: skip
FORBIDDEN_MODULES = {"urllib.request", "http.client", "http.server"}  # parse is fine
NETWORK_ALLOWED = {"slack.py": {"httpx2"}}
ORDER_WORDS = re.compile(r"submit_order|place_order|/v2/orders|cancel_order|replace_order")


def _full_imports(p: Path) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(ast.parse(p.read_text())):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.add(node.module)
    return out


def _imports(p: Path) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(ast.parse(p.read_text())):
        if isinstance(node, ast.Import):
            out |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.add(node.module.split(".")[0])
    return out


def test_package_files_found() -> None:
    assert len(list(PKG.glob("*.py"))) >= 5


def test_no_llm_or_order_imports() -> None:
    for p in PKG.glob("*.py"):
        bad = (_imports(p) & FORBIDDEN_IMPORTS) | (_full_imports(p) & FORBIDDEN_MODULES)
        assert not bad, f"{p.name} imports {bad}"


def test_only_slack_module_uses_http() -> None:
    for p in PKG.glob("*.py"):
        if "httpx2" in _imports(p):
            assert "httpx2" in NETWORK_ALLOWED.get(p.name, set()), p.name


def test_no_order_path_strings() -> None:
    for p in PKG.glob("*.py"):
        assert not ORDER_WORDS.search(p.read_text()), p.name


def test_no_module_shadows_stdlib() -> None:
    for p in PKG.glob("*.py"):
        assert p.stem not in sys.stdlib_module_names, p.name
