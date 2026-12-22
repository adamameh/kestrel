"""Purged and embargoed train/test splits over SESSION indices (Phase 4B).

Observations are sessions of the lake calendar (index 0..n-1), never calendar
days. A trade's return is attributed to its exit session; its label interval is
[entry session, exit session].

purge   train sessions dropped immediately BEFORE each test block
embargo train sessions dropped immediately AFTER each test block

``purge_embargo(specs)`` gives the defaults: purge = max holding period in
sessions; embargo = holding period + the sessions an indicator's warm-up history
can span (review finding: in CPCV a training session right after a test block
has indicator values built from test-period bars). Warm-up minutes are divided by
the shortest regular session (an early close, 210 minutes), so the embargo is
never short. ``check_no_overlap`` proves the purge against actual trade intervals;
walk_forward and cpcv run it on every fold when given the intervals.
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date

from kestrel_core.market_calendar import MarketCalendar
from kestrel_core.strategy_spec import DAILY_KINDS, GarchVol, StrategySpec
from kestrel_core.trades import PaperTrade

__all__ = [
    "Fold",
    "OverlapError",
    "check_no_overlap",
    "contiguous_groups",
    "cpcv_folds",
    "holding_sessions",
    "purge_and_embargo",
    "purge_embargo",
    "trade_intervals",
    "walk_forward_folds",
    "warmup_sessions",
]


class OverlapError(AssertionError):
    """A training observation's label interval touches a test session, or vice versa."""


@dataclass(frozen=True)
class Fold:
    train: tuple[int, ...]
    test: tuple[int, ...]
    test_groups: tuple[int, ...] = ()  # CPCV only

    def __post_init__(self) -> None:
        if not self.train or not self.test:
            raise ValueError("a fold needs train and test sessions")
        if set(self.train) & set(self.test):
            raise ValueError("train and test share a session")


def holding_sessions(spec: StrategySpec) -> int:
    """Max sessions one trade can span. Phase 4A specs are intraday only (the engine
    flattens every position before the close), so 1. A spec type that holds
    overnight must change this, and the overlap tests will catch it if not."""
    del spec  # every current spec is intraday
    return 1


RANGE_SESSIONS = 21  # 20 returns need 21 closes
# GARCH has no finite window. After 63 sessions a shock's weight is about 15% at a
# persistence of 0.97. Its parameters look back further (up to 1000 sessions).
GARCH_MEMORY_SESSIONS = 63
SHORTEST_SESSION_MINUTES = 210  # early close 09:30-13:00 ET


def warmup_sessions(spec: StrategySpec) -> int:
    """Sessions of history the engine keeps for indicators (re-seeded each session)."""
    bars = math.ceil(spec.warmup_bars * spec.bar_minutes / SHORTEST_SESSION_MINUTES)
    daily = [GARCH_MEMORY_SESSIONS if isinstance(o, GarchVol) else RANGE_SESSIONS
             for o in spec.operands() if isinstance(o, DAILY_KINDS)]  # fmt: skip
    return max([bars, *daily])


def purge_embargo(specs: Iterable[StrategySpec]) -> tuple[int, int]:
    """Default (purge, embargo) for a set of variants: the max over all of them."""
    specs = list(specs)
    if not specs:
        raise ValueError("no specs")
    purge = max(holding_sessions(s) for s in specs)
    embargo = max(holding_sessions(s) + warmup_sessions(s) for s in specs)
    return purge, embargo


def _blocks(idx: Iterable[int]) -> list[tuple[int, int]]:
    """Contiguous runs of sorted indices as (first, last)."""
    out: list[tuple[int, int]] = []
    for i in sorted(idx):
        if out and i == out[-1][1] + 1:
            out[-1] = (out[-1][0], i)
        else:
            out.append((i, i))
    return out


def purge_and_embargo(
    train: Iterable[int], test: Iterable[int], *, purge: int, embargo: int
) -> tuple[int, ...]:
    if purge < 0 or embargo < 0:
        raise ValueError("purge and embargo must be >= 0")
    blocks = _blocks(test)
    test_set = set(test)

    def keep(i: int) -> bool:
        if i in test_set:
            return False
        return not any(a - purge <= i < a or b < i <= b + embargo for a, b in blocks)

    return tuple(sorted(i for i in set(train) if keep(i)))


def walk_forward_folds(  # noqa: PLR0913 - keyword-only window description
    n_sessions: int,
    *,
    train_len: int,
    test_len: int,
    purge: int,
    embargo: int,
    step: int | None = None,
) -> list[Fold]:
    """Rolling windows: train [s-purge-train_len, s-purge), test [s, s+test_len).
    Train always precedes test, so the embargo never binds here; it is applied anyway
    through the shared helper."""
    if min(train_len, test_len) < 1:
        raise ValueError("train_len and test_len must be >= 1")
    if step is None:
        step = test_len
    if step < test_len:
        raise ValueError("step must be >= test_len (test windows may not overlap)")
    folds, s = [], train_len + purge
    while s + test_len <= n_sessions:
        test = range(s, s + test_len)
        train = purge_and_embargo(
            range(s - purge - train_len, s - purge), test, purge=purge, embargo=embargo
        )
        folds.append(Fold(train, tuple(test)))
        s += step
    if not folds:
        raise ValueError("not enough sessions for one walk-forward fold")
    return folds


def contiguous_groups(n_sessions: int, n_groups: int) -> list[tuple[int, ...]]:
    """Split 0..n-1 into n_groups contiguous groups whose sizes differ by at most 1."""
    if not 2 <= n_groups <= n_sessions:
        raise ValueError("need 2 <= n_groups <= n_sessions")
    base, extra = divmod(n_sessions, n_groups)
    out, start = [], 0
    for g in range(n_groups):
        size = base + (1 if g < extra else 0)
        out.append(tuple(range(start, start + size)))
        start += size
    return out


def cpcv_folds(
    n_sessions: int, *, n_groups: int, k_test: int, purge: int, embargo: int
) -> list[Fold]:
    """Combinatorial purged CV: one fold per choice of k_test test groups,
    in itertools.combinations order."""
    if not 1 <= k_test < n_groups:
        raise ValueError("need 1 <= k_test < n_groups")
    groups = contiguous_groups(n_sessions, n_groups)
    folds = []
    for combo in itertools.combinations(range(n_groups), k_test):
        test = [i for g in combo for i in groups[g]]
        rest = [i for g in range(n_groups) if g not in combo for i in groups[g]]
        train = purge_and_embargo(rest, test, purge=purge, embargo=embargo)
        folds.append(Fold(train, tuple(test), combo))
    return folds


def trade_intervals(
    trades: Iterable[PaperTrade], sessions: Sequence[date]
) -> list[tuple[int, int]]:
    """(entry session index, exit session index) of each trade."""
    pos = {d: i for i, d in enumerate(sessions)}
    out = []
    for t in trades:
        a = MarketCalendar.exchange_date(t.entry_ts)
        b = MarketCalendar.exchange_date(t.exit_ts)
        if a not in pos or b not in pos:
            raise ValueError(f"trade {t.trade_id} is outside the session list")
        out.append((pos[a], pos[b]))
    return out


def check_no_overlap(fold: Fold, intervals: Iterable[tuple[int, int]]) -> None:
    """Raise if any observation used in training has a label interval touching a test
    session, or any test observation's interval touches a training session.
    Observations are attributed to their exit session."""
    train, test = set(fold.train), set(fold.test)
    for a, b in intervals:
        span = set(range(a, b + 1))
        if b in train and span & test:
            raise OverlapError(f"training trade [{a}, {b}] overlaps a test session")
        if b in test and span & train:
            raise OverlapError(f"test trade [{a}, {b}] overlaps a training session")
