"""Static guards: one pipeline calls handlers, no network, no stdlib-shadowing modules."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
AGENTS = ROOT / "packages/kestrel_agents/src/kestrel_agents"
CORE = ROOT / "packages/kestrel_core/src/kestrel_core"
NETWORK = {
    "socket", "http", "urllib", "requests", "httpx", "httpx2", "aiohttp", "grpc",
    "google", "anthropic", "openai", "alpaca", "websockets", "ssl", "smtplib",
}  # fmt: skip


def _handler_calls(path: Path) -> list[int]:
    lines = []
    for node in ast.walk(ast.parse(path.read_text())):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "handler"
        ):
            lines.append(node.lineno)
    return lines


def test_only_runtime_calls_tool_handlers() -> None:
    callers = {p.name: _handler_calls(p) for p in AGENTS.glob("*.py")}
    assert {k for k, v in callers.items() if v} == {"runtime.py"}
    assert len(callers["runtime.py"]) == 1  # exactly one call site: _execute


def test_agents_package_imports_no_network_libraries() -> None:
    for p in AGENTS.glob("*.py"):
        for node in ast.walk(ast.parse(p.read_text())):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            for n in names:
                assert n.split(".")[0] not in NETWORK, f"{p.name} imports {n}"


def test_no_module_shadows_stdlib() -> None:
    for pkg in (CORE, AGENTS):
        for p in pkg.glob("*.py"):
            assert p.stem not in sys.stdlib_module_names, f"{p} shadows stdlib"
