"""The forward lane and the holdout never mix, in either direction (F36)."""

from __future__ import annotations

import ast
from datetime import date, time
from pathlib import Path

import pytest
from tests.ingest.test_lake_query_quality import session_bars
from tests.validation.test_guards import _imports, _names

from kestrel_core.market_calendar import SessionSpec
from kestrel_ingest.bars import rows_to_table
from kestrel_ingest.lake import write_partition, write_sessions
from kestrel_lake import forward
from kestrel_lake.forward import (
    FORWARD_ROOT,
    destination_problem,
    load_forward_bars,
    load_forward_policy,
    read_forward_sessions,
)
from kestrel_lake.holdout import HoldoutSealedError
from kestrel_lake.reader import load_bars
from kestrel_lake.schemas import LakeError

ROOT = Path(__file__).resolve().parents[2]
F = date(2026, 12, 21)


def _tree(root: Path, day: date) -> None:
    write_sessions(root, [SessionSpec(day, time(9, 30), time(16, 0))])
    write_partition(root, "QQQ", day.year, rows_to_table(session_bars(day)))


def test_policy_is_pinned() -> None:
    p = load_forward_policy()
    assert p.forward_start == F
    assert set(p.allowed_uses) == {"forecasting", "scoring"}
    with pytest.raises(LakeError):
        load_forward_policy(Path("missing.json"))


@pytest.mark.parametrize(
    ("root", "start", "end", "ok"),
    [
        (Path("data/lake"), date(2016, 1, 1), date(2025, 6, 17), True),
        (Path("data/lake"), date(2016, 1, 1), date(2025, 6, 18), False),
        (Path("data/lake"), F, F, False),
        (Path("elsewhere"), F, F, False),
        (FORWARD_ROOT, F, date(2027, 1, 5), True),
        (FORWARD_ROOT, date(2026, 12, 20), F, False),
    ],
)
def test_ingest_destinations(root: Path, start: date, end: date, *, ok: bool) -> None:
    assert (destination_problem(root, start, end) is None) == ok


def test_forward_reader_and_research_reader_see_disjoint_dates(tmp_path: Path) -> None:
    _tree(tmp_path, F)
    assert load_forward_bars("QQQ", F, F, tmp_path)
    assert [s.day for s in read_forward_sessions(tmp_path)] == [F]
    with pytest.raises(HoldoutSealedError):
        load_bars(tmp_path, "QQQ", F, F)
    with pytest.raises(LakeError, match="starts on"):
        load_forward_bars("QQQ", date(2026, 12, 18), F, tmp_path)
    _tree(tmp_path, date(2026, 12, 18))
    with pytest.raises(LakeError, match="holds rows before"):
        load_forward_bars("QQQ", F, F, tmp_path)


def test_only_ingest_and_the_forecast_job_reach_the_forward_lane() -> None:
    """Alias aware, scripts included, and one step removed (``forecast_data``)."""
    lane, data = "kestrel_lake.forward", "kestrel_validation.forecast_data"
    allowed = {
        "downloader.py": {f"{lane}.destination_problem"},  # writes; never reads back
        "cli.py": {f"{lane}.destination_problem"},
        "forecast_data.py": {f"{lane}.{n}" for n in (
            "load_forward_actions", "load_forward_bars", "read_forward_sessions")},
        "forecast_job.py": {f"{lane}.FORWARD_ROOT", f"{lane}.load_forward_policy",
                            f"{data}.ForwardInputs"},
        "forecast_cloud.py": {f"{lane}.FORWARD_ROOT", f"{lane}.load_forward_policy",
                              f"{data}.ForwardInputs"},  # the script; see below
        "forecast_govern.py": {f"{lane}.load_forward_policy"},  # the first day only
    }  # fmt: skip
    passes = "packages/kestrel_validation/src/kestrel_validation/forecast_cloud.py"
    seen = set()
    for p in [*ROOT.glob("packages/*/src/**/*.py"), *ROOT.glob("services/*/src/**/*.py"),
              *ROOT.glob("scripts/**/*.py")]:  # fmt: skip
        if p == Path(forward.__file__):
            continue
        got = {i for i in _imports(p) if i.startswith((lane, data))} - {lane, data}
        whole = {i for i in _names(p)[1] if i in (lane, data)}  # from kestrel_lake import forward
        mods = {a.name for n in ast.walk(ast.parse(p.read_text())) if isinstance(n, ast.Import)
                for a in n.names}  # fmt: skip
        assert not whole | (mods & {lane, data}), p
        if p == ROOT / passes:  # the cloud passes read a verified snapshot, nothing else
            assert got == {f"{data}.ForwardInputs"}, p
        elif got:
            assert got == allowed.get(p.name), p
            seen.add(p.name)
    assert seen == set(allowed)
