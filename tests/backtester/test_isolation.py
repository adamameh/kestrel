"""Static guards for Phase 4A: one code path, no network, no LLM, no order path."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKTESTER = ROOT / "services/backtester/src/kestrel_backtester"
LAKE = ROOT / "packages/kestrel_lake/src/kestrel_lake"
CORE = ROOT / "packages/kestrel_core/src/kestrel_core"
SHARED = [CORE / "signals.py", CORE / "strategy_spec.py", CORE / "adjust.py", CORE / "bars.py"]

NETWORK_OR_LLM = {
    "anthropic", "openai", "httpx", "httpx2", "requests", "urllib3", "aiohttp", "socket",
    "alpaca", "alpaca_trade_api", "google", "kestrel_executor", "kestrel_agents",
    "kestrel_alerts", "kestrel_gcp", "kestrel_ingest", "smtplib",
}  # fmt: skip
INDICATOR_NAMES = re.compile(r"(sma|ema|atr|vwap|rolling|crosses|indicator)", re.IGNORECASE)
ORDER_WORDS = re.compile(r"submit_order|place_order|/v2/orders|cancel_order|paper-api|api\.alpaca")


def _py(d: Path) -> list[Path]:
    files = sorted(d.glob("*.py"))
    assert files, d
    return files


def _imports(p: Path) -> set[str]:
    out: set[str] = set()
    for node in ast.walk(ast.parse(p.read_text())):
        if isinstance(node, ast.Import):
            out |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module:
            out.add(node.module)
    return out


def test_backtester_and_lake_use_no_network_llm_or_broker() -> None:
    for p in _py(BACKTESTER) + _py(LAKE) + SHARED:
        bad = {m for m in _imports(p) if m.split(".")[0] in NETWORK_OR_LLM}
        assert not bad, f"{p.relative_to(ROOT)} imports {bad}"
        assert not ORDER_WORDS.search(p.read_text()), p.name


def test_backtester_has_no_strategy_logic_of_its_own() -> None:
    """Hard rule 5: indicators and decisions live in kestrel_core.signals only."""
    for p in _py(BACKTESTER):
        tree = ast.parse(p.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.ClassDef):
                assert not INDICATOR_NAMES.search(node.name), f"{p.name}: {node.name}"
    engine = _imports(BACKTESTER / "engine.py")
    assert "kestrel_core.signals" in engine


def test_shared_core_does_not_depend_on_services() -> None:
    for p in _py(CORE):
        bad = {m for m in _imports(p) if m.split(".")[0].startswith("kestrel_")
               and not m.startswith("kestrel_core")}  # fmt: skip
        assert not bad, f"{p.name} imports {bad}"


def test_no_dynamic_code_execution_in_spec_path() -> None:
    for p in SHARED + _py(BACKTESTER):
        for node in ast.walk(ast.parse(p.read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                assert node.func.id not in {"eval", "exec", "compile", "__import__"}, p.name


def test_signals_never_use_a_full_back_adjusted_view() -> None:
    """Owner: signals use point-in-time adjustment only, never bars_1m_split_adj."""
    for p in [*_py(BACKTESTER), *SHARED, LAKE / "reader.py"]:
        assert "split_adj" not in p.read_text(), p.name
