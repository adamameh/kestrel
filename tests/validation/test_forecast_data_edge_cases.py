"""Forward inputs on a real Parquet tree, and the holdout's other edge (F36)."""

from __future__ import annotations

import json
from datetime import date, time, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from tests.ingest.test_lake_query_quality import session_bars

from kestrel_core.market_calendar import SessionSpec
from kestrel_ingest.bars import rows_to_table
from kestrel_ingest.lake import write_partition, write_sessions
from kestrel_lake import forward
from kestrel_lake.forward import load_forward_policy
from kestrel_lake.schemas import ACTION_SCHEMA, LakeError
from kestrel_lake.split import HOLDOUT_ACTIONS, HOLDOUT_BARS, HOLDOUT_SESSIONS, merge_lakes
from kestrel_models.base import FitError
from kestrel_validation.forecast_data import ForwardInputs

DAYS = [date(2026, 12, d) for d in (21, 22, 23, 24)]
PRICE = dict(zip(DAYS, (100.0, 101.0, 99.0, 102.0), strict=True))


def _spec(day: date) -> SessionSpec:
    return SessionSpec(day, time(9, 30), time(16, 0))


def _tree(root: Path, listed: list[date], with_bars: list[date]) -> Path:
    write_sessions(root, [_spec(d) for d in listed])
    rows = [r for d in with_bars for r in session_bars(d, price=PRICE[d])]
    write_partition(root, "QQQ", 2026, rows_to_table(rows))
    return root


def _actions(path: Path, *ex_dates: date) -> None:
    rows = [
        {"id": f"d{i}", "symbol": "QQQ", "type": "cash_dividend", "ex_date": d, "cash_rate": 1.0}
        for i, d in enumerate(ex_dates)
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.Table.from_pylist(rows, schema=ACTION_SCHEMA), path)


def test_a_later_dividend_does_not_rewrite_an_earlier_history(tmp_path: Path) -> None:
    """Catches back-adjustment with actions after the cutoff: governance's hash of an
    old session would change once a later dividend arrived."""
    root = _tree(tmp_path, DAYS, DAYS)
    read = ForwardInputs(root).history
    before = read("QQQ", DAYS[1])
    _actions(root / "corporate_actions" / "actions.parquet", DAYS[2])
    after = read("QQQ", DAYS[1])
    assert after == before
    assert after.data_hash() == before.data_hash()
    # Control: the action was read, and does apply from its ex date on.
    assert read("QQQ", DAYS[2]).ret[-1] > 100 * (99.0 / 101.0 - 1)
    _actions(root / "corporate_actions" / "actions.parquet", DAYS[1])
    assert read("QQQ", DAYS[1]).data_hash() != before.data_hash()


def test_sessions_after_the_cutoff_are_ignored(tmp_path: Path) -> None:
    """Catches lookahead, and a broken later day blocking an earlier rebuild."""
    short = _tree(tmp_path / "short", DAYS[:2], DAYS[:2])
    long = _tree(tmp_path / "long", DAYS, DAYS[:3])  # the last listed day has no bars
    a = ForwardInputs(short).history("QQQ", DAYS[1])
    b = ForwardInputs(long).history("QQQ", DAYS[1])
    assert a == b
    assert b.days == (DAYS[1],)
    assert a.data_hash() == b.data_hash()


@pytest.mark.parametrize(
    ("listed", "with_bars", "through", "why"),
    [
        # not stored yet: must not silently return the history up to the day before
        (DAYS[:2], DAYS[:2], DAYS[2], "no stored session"),
        # listed, no bars: in the middle and at the end
        (DAYS[:3], [DAYS[0], DAYS[2]], DAYS[2], "minutes present"),
        (DAYS[:3], DAYS[:2], DAYS[2], "minutes present"),
        # bars for a day the calendar lost: must not bridge the return across it
        ([DAYS[0], DAYS[2]], DAYS[:3], DAYS[2], "not a listed session"),
    ],
)
def test_a_missing_session_raises(
    tmp_path: Path, listed: list[date], with_bars: list[date], through: date, why: str
) -> None:
    root = _tree(tmp_path, listed, with_bars)
    with pytest.raises(FitError, match=why):
        ForwardInputs(root).history("QQQ", through)


def test_a_pre_forward_action_makes_the_forward_tree_unusable(tmp_path: Path) -> None:
    """Catches a forward-start check that looks at bars and sessions only."""
    root = _tree(tmp_path, DAYS, DAYS)
    _actions(root / "corporate_actions" / "actions.parquet", date(2026, 12, 18))
    with pytest.raises(LakeError, match="holds rows before"):
        ForwardInputs(root).history("QQQ", DAYS[1])


def test_a_forward_policy_inside_the_holdout_is_refused(
    tmp_path: Path,
) -> None:
    """Catches an off-by-one (or missing) overlap check: forward data in the holdout."""
    body: dict[str, Any] = json.loads(forward.FORWARD_POLICY_PATH.read_text())
    path = tmp_path / "forward.json"
    path.write_text(json.dumps(body | {"forward_start": "2026-12-18"}))  # holdout_end
    with pytest.raises(LakeError, match="overlaps"):
        load_forward_policy(path)
    path.write_text(json.dumps(body | {"forward_start": "2026-12-19"}))
    assert load_forward_policy(path).forward_start == date(2026, 12, 19)


def _batch(root: Path, kind: str, day: date) -> None:
    """A one-row-kind holdout batch dated ``day``."""
    b = root / "batch-0001"
    if kind == "actions":
        _actions(b / HOLDOUT_ACTIONS, day)
    elif kind == "sessions":
        write_sessions(b, [_spec(day)])
        (b / "calendar" / "sessions.parquet").rename(b / HOLDOUT_SESSIONS)
    else:
        write_partition(b, "QQQ", day.year, rows_to_table(session_bars(day)))
        part = b / f"bars_1m/symbol=QQQ/year={day.year}"
        (part / "data.parquet").rename(part / HOLDOUT_BARS)


@pytest.mark.parametrize("kind", ["bars", "sessions", "actions"])
def test_merge_refuses_holdout_rows_after_the_holdout_end(tmp_path: Path, kind: str) -> None:
    """Catches forward data being relabelled as holdout, in any of the three tables."""
    end = date(2026, 12, 18)
    _batch(tmp_path / "ok", kind, end)
    merge_lakes(tmp_path / "research", tmp_path / "ok", tmp_path / "merged-ok")
    _batch(tmp_path / "bad", kind, end + timedelta(days=1))
    with pytest.raises(LakeError, match="after the holdout end"):
        merge_lakes(tmp_path / "research", tmp_path / "bad", tmp_path / "merged-bad")
    assert not (tmp_path / "merged-bad").exists()


def test_an_excluded_session_is_skipped_and_never_bridged(tmp_path: Path) -> None:
    """The day has no row, nor has the next one: its return needs the broken close."""
    root = _tree(tmp_path, DAYS, [DAYS[0], DAYS[2], DAYS[3]])  # DAYS[1] has no bars
    read = ForwardInputs(root)
    assert read.fault("QQQ", DAYS[1]) == "0 of 390 minutes present"
    assert read.fault("QQQ", DAYS[2]) is None
    out = {DAYS[1]}
    assert read.history("QQQ", DAYS[3], out).days == (DAYS[3],)
    for d in (DAYS[1], DAYS[2]):
        with pytest.raises(FitError, match="excluded"):
            read.history("QQQ", d, out)
    with pytest.raises(FitError, match="minutes present"):
        read.history("QQQ", DAYS[3])  # without the exclusion the lane stays blocked


def test_corrupt_and_cut_off_sessions_are_faults_and_a_bad_price_is_not(tmp_path: Path) -> None:
    rows = {d: session_bars(d, price=PRICE[d]) for d in DAYS}
    rows[DAYS[1]][100]["high"] = 0.01  # impossible: below the open
    rows[DAYS[2]] = rows[DAYS[2]][:-30]  # the download stopped at 15:30
    write_sessions(tmp_path, [_spec(d) for d in DAYS])
    write_partition(tmp_path, "QQQ", 2026, rows_to_table([r for d in DAYS for r in rows[d]]))
    read = ForwardInputs(tmp_path)
    assert "corrupt" in str(read.fault("QQQ", DAYS[1]))
    assert read.fault("QQQ", DAYS[2]) == "the first or last minute is missing"
    assert read.fault("QQQ", DAYS[3]) is None  # a large move is not a fault
    with pytest.raises(FitError, match="no stored session"):
        read.fault("QQQ", date(2026, 12, 28))
