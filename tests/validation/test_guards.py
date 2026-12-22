"""Static guards for Phase 4B (rule 12 separation, sealed holdout, one trial path).

Names are collected alias-aware: an ``import x as y`` / ``from m import x as y``
records both ``x`` and ``m.x``, so renaming on import does not hide a use. These
guards catch accidents and sloppy code, not a determined in-process attacker;
the IAM wall before Phase 5 is the real boundary (DECISIONS.md)."""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SRC_DIRS = sorted([*ROOT.glob("packages/*/src/*"), *ROOT.glob("services/*/src/*")])
VALIDATION = ROOT / "packages/kestrel_validation/src/kestrel_validation"
LAKE = ROOT / "packages/kestrel_lake/src/kestrel_lake"
INGEST = ROOT / "services/ingest/src/kestrel_ingest"
RESEARCH = ROOT / "services/research/src/kestrel_research"
BACKTESTER = ROOT / "services/backtester/src/kestrel_backtester"
PROMOTION = VALIDATION / "promotion.py"
TRIALS = VALIDATION / "trials.py"
GATES = VALIDATION / "gates.py"
HARNESS = VALIDATION / "harness.py"


def _files() -> list[Path]:
    out = [p for d in SRC_DIRS if d.is_dir() for p in d.rglob("*.py")]
    assert len(out) > 50
    return out


def _names(p: Path) -> tuple[set[str], set[str], set[str]]:
    """(imported modules, fully qualified imported names, every identifier used,
    including imported names and attribute names)."""
    mods, names, used = set(), set(), set()
    for node in ast.walk(ast.parse(p.read_text())):
        if isinstance(node, ast.Import):
            for a in node.names:
                mods.add(a.name)
                used.add(a.name.split(".")[-1])
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.add(node.module)
            for a in node.names:
                names.add(f"{node.module}.{a.name}")
                used.add(a.name)
        elif isinstance(node, ast.Attribute):
            used.add(node.attr)
        elif isinstance(node, ast.Name):
            used.add(node.id)
        # keyword arguments f(entry_override=...) and parameters def f(entry_override)
        elif isinstance(node, ast.keyword | ast.arg) and node.arg is not None:
            used.add(node.arg)
    return mods, names, used


def _imports(p: Path) -> set[str]:
    """Every module a file imports, counting ``from m import x`` as m and m.x."""
    mods, names, _ = _names(p)
    return mods | names


def _rel(p: Path) -> str:
    return str(p.relative_to(ROOT))


def _in(p: Path, *dirs: Path) -> bool:
    return any(p.is_relative_to(d) for d in dirs)


def test_only_promotion_issues_holdout_grants_or_records_holdout_reads() -> None:
    for p in _files():
        if p == LAKE / "holdout.py":
            continue
        imports, (_, _, used) = _imports(p), _names(p)
        assert not {"_GRANT_KEY", "_ISSUED", "_Key"} & used, _rel(p)
        if p == PROMOTION:
            continue
        assert "issue_grant" not in used, _rel(p)
        if p == VALIDATION / "submissions.py":
            # Phase 4E guard revision (owner: governance runs every backtest): the
            # drain may import exactly the request runners, nothing holdout-side.
            got = {i for i in imports if i.startswith("kestrel_validation.promotion.")}
            assert got == {
                "kestrel_validation.promotion." + n
                for n in ("TrialRequest", "run_requested_trial", "run_requested_robustness")
            }
        else:
            assert "kestrel_validation.promotion" not in imports, _rel(p)
        assert "open_holdout" not in used, _rel(p)
        if p != TRIALS:
            assert "record_holdout_read" not in used, _rel(p)
        if not _in(p, LAKE):
            assert "HoldoutGrant" not in used, f"{_rel(p)} may not touch grants"
    _, names, used = _names(PROMOTION)
    assert "kestrel_lake.holdout.issue_grant" in names
    assert "record_holdout_read" in used


def test_no_dynamic_lookup_in_research_backtester_or_validation() -> None:
    """getattr/importlib could reach a guarded name by string."""
    for d in (RESEARCH, BACKTESTER, VALIDATION):
        for p in d.rglob("*.py"):
            _, _, used = _names(p)
            assert not {"getattr", "importlib", "__import__", "eval", "exec"} & used, _rel(p)


def test_unsealed_lake_access_is_ingest_only() -> None:
    for p in _files():
        imports, (_, _, used) = _imports(p), _names(p)
        if _in(p, LAKE):
            continue
        assert "kestrel_lake.query" not in imports, f"{_rel(p)}: use kestrel_lake.reader"
        assert not {"_connect", "_sealed_connect", "_read_sessions", "_query"} & used, _rel(p)
        if not _in(p, INGEST):
            assert "kestrel_lake.ingest_access" not in imports, _rel(p)
            assert not {m for m in imports if m.startswith("kestrel_ingest")}, _rel(p)


def test_raw_parquet_and_sql_only_in_lake_and_ingest() -> None:
    raw = {"duckdb", "pyarrow", "pandas", "polars", "sqlite3"}
    for p in _files():
        if _in(p, LAKE, INGEST):
            continue
        assert not {m for m in _imports(p) if m.split(".")[0] in raw}, _rel(p)
        text = p.read_text()
        assert "read_parquet" not in text, _rel(p)
        assert "parquet_scan" not in text, _rel(p)


def test_only_the_harness_runs_backtests() -> None:
    harness = VALIDATION / "harness.py"
    for p in _files():
        if p in (harness, BACKTESTER / "engine.py"):
            continue
        _, _, used = _names(p)
        assert "run_backtest" not in used, f"{_rel(p)} must go through run_trial"


def test_only_governance_builds_registry_stores() -> None:
    """Research cannot pick a registry: stores and the governance path stay in
    trials.py; everyone else uses governance_registry()."""
    banned = {"InMemoryLedgerStore", "JsonlLedgerStore", "GOVERNANCE_DIR", "JsonlAuditLog"}
    for p in _files():
        if p in (TRIALS, VALIDATION / "local_audit.py"):
            continue
        _, _, used = _names(p)
        if p == GATES:  # the gate ledger's own audit anchor (Phase 4D)
            assert used & banned == {"JsonlAuditLog"}, _rel(p)
            continue
        assert not banned & used, _rel(p)
        if p != TRIALS:
            assert "TrialRegistry(" not in p.read_text(), _rel(p)


def test_validation_has_no_network_llm_or_broker() -> None:
    banned = {"anthropic", "openai", "httpx", "httpx2", "requests", "urllib3", "aiohttp",
              "socket", "alpaca", "google", "kestrel_executor", "kestrel_agents",
              "kestrel_alerts", "kestrel_gcp", "smtplib", "subprocess"}  # fmt: skip
    for p in VALIDATION.rglob("*.py"):
        assert not {m for m in _imports(p) if m.split(".")[0] in banned}, _rel(p)


def test_guard_name_collection_sees_aliases(tmp_path: Path) -> None:
    src = tmp_path / "evil.py"
    src.write_text(
        "from kestrel_backtester.engine import run_backtest as rb\n"
        "from kestrel_validation import promotion\n"
        "import duckdb as d\n"
    )
    mods, names, used = _names(src)
    assert "run_backtest" in used
    assert "kestrel_validation.promotion" in names
    assert "duckdb" in mods


EXECUTOR = ROOT / "services/executor/src/kestrel_executor"
SIGNALS = ROOT / "packages/kestrel_core/src/kestrel_core/signals.py"


def _strings(p: Path) -> set[str]:
    return {n.value for n in ast.walk(ast.parse(p.read_text()))
            if isinstance(n, ast.Constant) and isinstance(n.value, str)}  # fmt: skip


def test_only_the_harness_passes_entry_override() -> None:
    """Phase 4C: the validation-only entry override reaches the engine only through
    run_nulls -> run_backtest -> SignalEngine. Also catches **{"entry_override": f}
    and assigning the private attribute (review findings)."""
    allowed = {SIGNALS, BACKTESTER / "engine.py", VALIDATION / "harness.py"}
    for p in _files():
        _, _, used = _names(p)
        if p != SIGNALS:
            assert "_entry_override" not in used, f"{_rel(p)} may not touch _entry_override"
        if p in allowed:
            continue
        assert "entry_override" not in used, f"{_rel(p)} may not pass entry_override"
        assert "entry_override" not in _strings(p), f"{_rel(p)}: entry_override by string"


def test_executor_builds_engines_only_through_signal_path() -> None:
    signal_path = EXECUTOR / "signal_path.py"
    assert "check_no_entry_override" in signal_path.read_text()
    for p in EXECUTOR.rglob("*.py"):
        _, _, used = _names(p)
        assert "entry_override" not in used, _rel(p)
        if p != signal_path:
            assert "SignalEngine" not in used, f"{_rel(p)}: use build_signal_engine"
            assert "on_bar" not in used, f"{_rel(p)}: use signal_path.decide"


# ----------------------------------------------------------------- Phase 4D
def test_only_governance_writes_gate_records() -> None:
    """Rule 12: the gate store, its location and its writers stay in gates.py and
    promotion.py. Everyone else may only READ through gate_status."""
    store_names = {"GateStore", "JsonlGateLedger", "InMemoryGateLedger", "GATES_DIR",
                   "GATES_PATH", "_governance_gate_store", "_status_of"}  # fmt: skip
    writers = {"evaluate_candidate", "enable_paper_auto", "revoke_gate", "LAKE_ROOT",
               "COSTS_PATH"}  # fmt: skip
    # Phase 4E guard revision (owner): the one governance entry point, which
    # refuses unless it runs as kst-governance, may call evaluate_candidate.
    job = ROOT / "scripts" / "governance_job.py"
    for p in [*_files(), *sorted((ROOT / "scripts").rglob("*.py"))]:
        _, _, used = _names(p)
        if p in (GATES, PROMOTION):
            continue
        assert not store_names & used, f"{_rel(p)} may not build or locate the gate store"
        allowed = {"evaluate_candidate"} if p == job else set()
        assert not (writers - allowed) & used, f"{_rel(p)} may not request gate writes directly"
        if p == job:
            assert "_as_governance" in used, "the governance job must check its identity"
        text = p.read_text()
        assert "GateStore(" not in text, _rel(p)
    _, names, used = _names(PROMOTION)
    assert "kestrel_validation.gates._governance_gate_store" in names


def test_only_promotion_replays_or_runs_the_holdout() -> None:
    for p in _files():
        if p in (HARNESS, PROMOTION):
            continue
        _, _, used = _names(p)
        assert not {"replay_trial", "holdout_backtest", "variant_returns"} & used, _rel(p)


def test_gate_thresholds_are_read_only_from_governance_config() -> None:
    """No source file may hard-code a gate threshold by building GateConfig itself."""
    for p in _files():
        if p == GATES:
            continue
        assert "GateConfig(" not in p.read_text(), _rel(p)
        assert "GateConfig.model_validate" not in p.read_text(), _rel(p)


def test_only_the_robustness_path_writes_evidence_or_claims_a_parent() -> None:
    """Reviewer (4D): the gates judge robustness records and perturbation clusters,
    so only the harness/robustness code may write them (rule 12). promotion.py and
    trials.py read ``perturbation_of``; nothing else may name it. Phase 4E: the
    governance drain (submissions.py) appends submitted robustness records through
    the same registry checks; the gate job recomputes them anyway (recompute.py)."""
    writers = {VALIDATION / "robustness.py", HARNESS, TRIALS, VALIDATION / "submissions.py"}
    scripts = sorted((ROOT / "scripts").rglob("*.py"))
    assert scripts
    for p in [*_files(), *scripts]:
        _, _, used = _names(p)
        if p not in writers:
            assert "record_robustness" not in used, _rel(p)
        if p not in writers | {PROMOTION}:
            assert "perturbation_of" not in used, _rel(p)


def test_only_the_holdout_run_warms_up_on_earlier_bars() -> None:
    """Owner (F45): research trials get no warm-up bars, so they stay reproducible."""
    allowed = {PROMOTION, HARNESS, BACKTESTER / "engine.py"}
    for p in _files():
        if p not in allowed:
            assert "warmup_1m" not in _names(p)[2], _rel(p)
