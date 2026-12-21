"""Purged and embargoed splits: no test trade overlaps training data."""

from __future__ import annotations

import math
from datetime import date

import pytest
from tests.validation.synth import window_spec

from kestrel_validation.splits import (
    Fold,
    OverlapError,
    check_no_overlap,
    contiguous_groups,
    cpcv_folds,
    holding_sessions,
    purge_and_embargo,
    trade_intervals,
    walk_forward_folds,
)


def _labels(n: int, h: int) -> list[tuple[int, int]]:
    """One trade per session that exits h-1 sessions after entry (holding h sessions)."""
    return [(i, i + h - 1) for i in range(n - h + 1)]


def test_purge_and_embargo_drop_neighbours_of_each_test_block() -> None:
    train = range(20)
    test = [5, 6, 7, 14, 15]
    kept = purge_and_embargo(train, test, purge=2, embargo=1)
    assert set(kept) == set(range(20)) - {3, 4, 5, 6, 7, 8, 12, 13, 14, 15, 16}
    assert purge_and_embargo(train, test, purge=0, embargo=0) == tuple(
        i for i in range(20) if i not in test
    )
    with pytest.raises(ValueError, match=">= 0"):
        purge_and_embargo(train, test, purge=-1, embargo=0)


def test_walk_forward_windows_roll_by_session_and_train_precedes_test() -> None:
    folds = walk_forward_folds(100, train_len=30, test_len=10, purge=2, embargo=2)
    assert len(folds) == 6
    for f in folds:
        assert len(f.train) == 30
        assert len(f.test) == 10
        assert max(f.train) + 2 < min(f.test)  # purge gap of 2 sessions
    assert [f.test[0] for f in folds] == [32, 42, 52, 62, 72, 82]
    with pytest.raises(ValueError, match="not enough"):
        walk_forward_folds(10, train_len=30, test_len=10, purge=1, embargo=1)


@pytest.mark.parametrize("h", [1, 2, 3, 5])
def test_purge_and_embargo_sized_to_holding_period_prevent_overlap(h: int) -> None:
    n = 120
    labels = _labels(n, h)
    for f in walk_forward_folds(n, train_len=40, test_len=15, purge=h, embargo=h):
        check_no_overlap(f, labels)
    for f in cpcv_folds(n, n_groups=6, k_test=2, purge=h, embargo=h):
        check_no_overlap(f, labels)


@pytest.mark.parametrize("h", [3, 5])
def test_check_bites_when_embargo_is_too_small(h: int) -> None:
    """Trades exiting in a test group but entered in the train sessions before it, or
    exiting in train after a test block: an undersized purge/embargo must be caught."""
    labels = _labels(120, h)
    folds = cpcv_folds(120, n_groups=6, k_test=2, purge=h - 2, embargo=h - 2)
    failures = 0
    for f in folds:
        try:
            check_no_overlap(f, labels)
        except OverlapError:
            failures += 1
    assert failures > 0


def test_cpcv_split_and_path_counts() -> None:
    folds = cpcv_folds(60, n_groups=6, k_test=2, purge=1, embargo=1)
    assert len(folds) == math.comb(6, 2)
    groups = contiguous_groups(60, 6)
    for g in range(6):
        assert sum(g in f.test_groups for f in folds) == math.comb(5, 1)
    for f in folds:
        assert set(f.test) == {i for g in f.test_groups for i in groups[g]}
        assert not set(f.train) & set(f.test)
    assert [len(g) for g in contiguous_groups(10, 3)] == [4, 3, 3]


def test_fold_rejects_shared_sessions() -> None:
    with pytest.raises(ValueError, match="share"):
        Fold((1, 2), (2, 3))


def test_intraday_specs_hold_one_session_and_engine_trades_never_overlap() -> None:
    from tests.backtester.helpers import calendar, run  # noqa: PLC0415
    from tests.validation.synth import CLOSE, edge_bars, weekdays  # noqa: PLC0415

    days = weekdays(date(2024, 1, 2), 60)
    s = window_spec(10, 40)
    res = run(s, edge_bars(0, days, drift_per_min=0.0), cal=calendar(days, close=CLOSE))
    assert holding_sessions(s) == 1
    iv = trade_intervals(res.trades, days)
    assert iv
    assert all(a == b for a, b in iv)  # intraday: entry and exit same session
    h = holding_sessions(s)
    for f in cpcv_folds(len(days), n_groups=6, k_test=2, purge=h, embargo=h):
        check_no_overlap(f, iv)
