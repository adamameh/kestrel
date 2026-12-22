"""Phase 4C: how far is the pruned null sampler from uniform?

A small case where the uniform distribution can be enumerated: a fake engine with
D days of B eligible bars each, at most ``per_day`` entries a day, and each trade
holding ``hold`` bars (no new entry while it is open). A K-set of bars is FEASIBLE
when the fake engine turns all K into trades. The ideal null is uniform over the
feasible K-sets. We draw N nulls with the real sampler (``null._one_null``) and
report the total variation distance (TVD) to uniform. For scale, we also report
the TVD of N truly uniform draws (pure sampling noise).

The sampler is NOT exactly uniform. When two draws collide (same day, or inside
another trade's hold), the engine keeps the EARLIER one. Phase 4D added a random
tie-break: the survivor of each collision group is chosen uniformly. Measured
(N=20000): case 1 (daily limit only) went from TVD 0.062 to 0.020, near the
sampling noise of 0.015. Case 2 (with a hold) went from 0.076 to 0.050: still
about 3x noise, so a residual bias from overlapping holds remains. These tests
bound it. Results are in DECISIONS.md.
"""

from __future__ import annotations

import itertools
import random
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from kestrel_validation.null import BarKey, _one_null

N = 20_000


@dataclass(frozen=True)
class _Bar:
    symbol: str
    ts: datetime


@dataclass(frozen=True)
class _Trade:
    symbol: str
    entry_ts: datetime
    exit_ts: datetime


@dataclass(frozen=True)
class _Result:
    trades: tuple[_Trade, ...]


def _pool(days: int, bars: int) -> list[BarKey]:
    base = [date(2024, 1, 2) + timedelta(days=d) for d in range(days)]
    return [("QQQ", datetime(d.year, d.month, d.day, 15, m, tzinfo=UTC))
            for d in base for m in range(bars)]  # fmt: skip


Run = Callable[[Any], tuple[Any, tuple[float, ...]]]


def _engine(pool: list[BarKey], per_day: int, hold: int) -> Run:
    """Walk the bars in time order; enter on a drawn bar if the day still has room
    and no trade is open. Entry fills at the next bar; exit ``hold`` bars later."""
    step = timedelta(minutes=1)

    def run(override: Callable[[Any], bool]) -> tuple[_Result, tuple[float, ...]]:
        trades, used = [], Counter[date]()
        busy: datetime | None = None
        for sym, ts in pool:
            if busy is not None and (ts < busy and ts.date() == busy.date()):
                continue
            if override(_Bar(sym, ts)) and used[ts.date()] < per_day:
                exit_ts = ts + step * (1 + hold)
                trades.append(_Trade(sym, ts + step, exit_ts))
                used[ts.date()] += 1
                busy = exit_ts
        return _Result(tuple(trades)), ()

    return run


def _feasible(pool: list[BarKey], k: int, run: Callable[[Any], Any]) -> list[frozenset[BarKey]]:
    out = []
    for combo in itertools.combinations(pool, k):
        picks = frozenset(combo)
        res, _ = run(lambda b, p=picks: (b.symbol, b.ts) in p)
        if len(res.trades) == k:
            out.append(picks)
    return out


def _tvd(counts: Counter[frozenset[BarKey]], support: list[frozenset[BarKey]], n: int) -> float:
    u = 1 / len(support)
    return 0.5 * sum(abs(counts.get(s, 0) / n - u) for s in support)


def _measure(
    days: int, bars: int, k: int, per_day: int, hold: int
) -> tuple[float, float, int, float]:
    """(TVD of matched nulls to uniform, TVD of N uniform draws, #feasible sets,
    drop rate = share of nulls that ended unmatched)."""
    pool = _pool(days, bars)
    run = _engine(pool, per_day, hold)
    support = _feasible(pool, k, run)
    counts: Counter[frozenset[BarKey]] = Counter()
    dropped = 0
    for i in range(N):
        rng = random.Random(f"uniformity:{i}")
        captured: list[frozenset[BarKey]] = []

        def rec(override: Callable[[Any], bool], cap: list[frozenset[BarKey]] = captured) -> Any:
            res, rets = run(override)
            cap.append(frozenset((t.symbol, t.entry_ts - timedelta(minutes=1))
                                 for t in res.trades))  # fmt: skip
            return res, rets

        got = _one_null(rec, pool=pool, k=k, bar_minutes=1, rng=rng, max_rounds=50,
                        max_per_day=per_day)  # fmt: skip
        if got is None:  # pool exhausted: unmatched, left out (as in simulate_nulls)
            dropped += 1
            continue
        final = captured[-1]
        assert len(final) == k
        assert final in support  # the sampler only ever returns feasible sets
        counts[final] += 1
    n_ok = N - dropped
    rng = random.Random("uniform-baseline")
    base = Counter(rng.choice(support) for _ in range(n_ok))
    return _tvd(counts, support, n_ok), _tvd(base, support, n_ok), len(support), dropped / N


@pytest.mark.parametrize(
    ("days", "bars", "k", "per_day", "hold", "max_tvd", "biased"),
    [
        # Measured (N=20000), 4D tie-break: tvd 0.020 vs uniform noise 0.015, drop 0.
        # (4C, earliest-wins: 0.062.) Within noise: no detectable bias left.
        (3, 4, 2, 1, 0, 0.03, False),  # daily limit only: 48 feasible sets
        # Measured, 4D: tvd 0.050 vs noise 0.017, drop 0. (4C: 0.076, drop 0.0008.)
        (2, 5, 3, 2, 1, 0.065, True),  # daily limit 2 plus a 1-bar hold
    ],
)
def test_pruned_sampler_distance_from_uniform(  # noqa: PLR0913, PLR0917 - parametrized case
    days: int, bars: int, k: int, per_day: int, hold: int, max_tvd: float, biased: bool
) -> None:
    tvd, noise, n_sets, drop = _measure(days, bars, k, per_day, hold)
    print(f"\nfeasible={n_sets} tvd={tvd:.4f} uniform-noise={noise:.4f} drop={drop:.4f}")  # noqa: T201
    assert noise < 0.03  # sanity: N is large enough to see a bias
    if biased:
        assert tvd > 2 * noise  # residual bias with holds is real (documented)
    else:
        assert tvd < 2 * noise  # indistinguishable from uniform at this N
    assert tvd < max_tvd
    assert drop < 0.01
