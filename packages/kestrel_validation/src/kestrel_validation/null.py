"""Random-entry null strategies (Phase 4C).

A null keeps everything about the candidate except WHEN it enters: same universe,
direction, exits, stop, target, sizing, costs, entry window and daily entry
limit, all decided by the one signal engine (``entry_override``). Owner (Phase
4C): each null has EXACTLY the candidate's trade count K.

Sampling one null:

1. List the eligible entry bars: every (symbol, bar) at the spec's bar size whose
   entry ``entry_window_block`` does not block (flatten window, entry start and
   cutoff, zero-volume bar). This list does not depend on the strategy's state.
2. Draw K of them uniformly without replacement and run the backtest with an
   override that is true on exactly those bars.
3. Some draws cannot become trades given the others: the position is still open,
   the daily entry limit is used up, sizing or the risk bucket rejects it, or the
   stop is undefined (ATR not warm). Such draws are dropped from the pool and
   replaced by fresh uniform draws from the rest of the pool. Before redrawing, the
   pool also drops bars that the trades already placed make untradeable: bars of a
   symbol while its position is pending or open (signal bar up to its exit), and
   every bar of a symbol-session whose daily entry limit is used up. Without this
   step, redraws keep landing in sessions that are already full, and convergence
   took dozens of backtests per null. Repeat until all K draws are trades, or the
   pool runs out, or ``max_rounds`` is reached ("unmatched": reported and left out
   of the distribution).

Collisions (Phase 4D): when two draws collide (inside another trade's hold, or in
a symbol-session whose daily limit is used up) the engine keeps the EARLIER one.
To remove that early-bar bias, each collision group (a realized trade plus the
draws it blocked) keeps one member chosen uniformly at random; the others leave
the pool, as lost draws always did. Draws lost for other reasons (sizing, risk
bucket, no stop yet) are simply dropped.

The result is a uniform-random choice among entry bars that can be traded, not an
exactly uniform draw over every feasible K-set (measured in
tests/validation/test_null_uniformity.py: no detectable bias with a daily limit
only, a small residual bias with overlapping holds). That is good enough for a null.

The candidate's p-value is (1 + #nulls with Sharpe >= candidate) / (1 + #nulls),
the usual empirical-rank estimate. It never reaches 0. This module reports it and
passes no verdict; the Phase 4D gates judge it (gate_checks.py).

This module cannot run a backtest itself. ``kestrel_validation.harness.run_nulls``
passes it the runner and records the result.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from kestrel_backtester.engine import BacktestResult
from kestrel_core.bars import Bar, resample
from kestrel_core.market_calendar import MarketCalendar
from kestrel_core.signals import EntryOverride, SessionInfo, entry_window_block
from kestrel_core.strategy_spec import StrategySpec
from kestrel_validation.stats import compounded_return, quantile, sharpe_or_zero

__all__ = ["NullResult", "NullSettings", "eligible_entry_bars", "simulate_nulls"]

BarKey = tuple[str, datetime]  # (symbol, bar start ts at the spec's bar size)
Runner = Callable[[EntryOverride], tuple[BacktestResult, tuple[float, ...]]]


class NullSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seed: int  # required: every run must be reproducible from its record
    n_nulls: int = Field(default=500, ge=1, le=10_000)
    max_rounds: int = Field(default=50, ge=1, le=1_000)

    def as_json(self) -> dict[str, JsonValue]:
        return self.model_dump(mode="json")


@dataclass(frozen=True)
class NullResult:
    k_trades: int
    n_eligible: int
    candidate_sharpe: float
    candidate_total_return: float
    null_sharpes: tuple[float, ...]  # completed (matched) nulls only, in seed order
    null_total_returns: tuple[float, ...]
    rounds: tuple[int, ...]  # backtests used per completed null
    n_unmatched: int

    @property
    def n_completed(self) -> int:
        return len(self.null_sharpes)

    @property
    def drop_rate(self) -> float:
        """Share of requested nulls that could not match the trade count (left out
        of the distribution). High = the null cannot be evaluated (4D follow-up)."""
        total = self.n_completed + self.n_unmatched
        return self.n_unmatched / total if total else 1.0

    @staticmethod
    def _p(null: Sequence[float], cand: float) -> float | None:
        if not null:
            return None
        return (1 + sum(x >= cand for x in null)) / (1 + len(null))

    @property
    def p_value_sharpe(self) -> float | None:
        return self._p(self.null_sharpes, self.candidate_sharpe)

    @property
    def p_value_total_return(self) -> float | None:
        return self._p(self.null_total_returns, self.candidate_total_return)

    def summary(self) -> dict[str, JsonValue]:
        """Ledger summary. Non-finite values (a constant non-zero series has Sharpe
        +/-inf for ranking) become None: inf cannot be stored in the ledger."""

        def q(xs: Sequence[float], p: float) -> float | None:
            fin = [x for x in xs if math.isfinite(x)]
            return quantile(fin, p) if fin else None

        return {
            "k_trades": self.k_trades,
            "n_eligible": self.n_eligible,
            "n_completed": self.n_completed,
            "n_unmatched": self.n_unmatched,
            "drop_rate": self.drop_rate,
            "candidate_sharpe": finite_or_none(self.candidate_sharpe),
            "candidate_total_return": finite_or_none(self.candidate_total_return),
            "p_value_sharpe": self.p_value_sharpe,
            "p_value_total_return": self.p_value_total_return,
            "null_sharpe_p05": q(self.null_sharpes, 0.05),
            "null_sharpe_p50": q(self.null_sharpes, 0.50),
            "null_sharpe_p95": q(self.null_sharpes, 0.95),
            "max_rounds_used": max(self.rounds) if self.rounds else None,
        }

    def to_json(self) -> dict[str, Any]:
        return {
            **self.summary(),
            "null_sharpes": [repr(x) for x in self.null_sharpes],  # repr keeps inf
            "null_total_returns": [repr(x) for x in self.null_total_returns],
            "rounds": list(self.rounds),
        }

    def sha256(self) -> str:
        blob = json.dumps(self.to_json(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()


def finite_or_none(x: float) -> float | None:
    return x if math.isfinite(x) else None


def eligible_entry_bars(
    spec: StrategySpec, bars_1m: Mapping[str, Sequence[Bar]], calendar: MarketCalendar
) -> list[BarKey]:
    """Every (symbol, bar ts) the spec's entry window allows, at its bar size."""
    raw = {s: list(bars_1m[s]) for s in spec.universe}
    days = sorted({b.day for seq in raw.values() for b in seq})
    sessions: dict[Any, SessionInfo] = {}
    for d in days:
        si = SessionInfo.from_calendar(calendar, d)
        if si is None:
            raise ValueError(f"bars on closed day {d.isoformat()}")
        sessions[d] = si
    bounds = [(si.open_utc, si.close_utc) for si in sessions.values()]
    out: list[BarKey] = []
    for sym in spec.universe:
        for b in resample(raw[sym], spec.bar_minutes, bounds):
            if entry_window_block(spec, b, sessions[b.day]) is None:
                out.append((sym, b.ts))
    return sorted(out)


def _signal_bars(result: BacktestResult, bar_minutes: int) -> set[BarKey]:
    """The signal bar of every trade: entries fill at the open of the bar right
    after the signal bar (one-bar time in force), so signal ts = entry ts - size."""
    step = timedelta(minutes=bar_minutes)
    return {(t.symbol, t.entry_ts - step) for t in result.trades}


def _member(picks: frozenset[BarKey]) -> EntryOverride:
    return lambda bar: (bar.symbol, bar.ts) in picks


def _spans(trades: Sequence[Any], bar_minutes: int) -> list[tuple[BarKey, datetime]]:
    """(signal bar, exit ts) of every trade."""
    step = timedelta(minutes=bar_minutes)
    return [((t.symbol, t.entry_ts - step), t.exit_ts) for t in trades]


def _blocked(
    trades: Sequence[Any], pool: set[BarKey], bar_minutes: int, max_per_day: int
) -> set[BarKey]:
    """Pool bars the placed trades make untradeable (see the module docstring)."""
    out: set[BarKey] = set()
    per_day: dict[tuple[str, date], int] = {}
    spans: dict[str, list[tuple[datetime, datetime]]] = {}
    for (sym, sig), exit_ts in _spans(trades, bar_minutes):
        spans.setdefault(sym, []).append((sig, exit_ts))
        k = (sym, MarketCalendar.exchange_date(sig))
        per_day[k] = per_day.get(k, 0) + 1
    full = {k for k, n in per_day.items() if n >= max_per_day}
    for sym, ts in pool:
        if (sym, MarketCalendar.exchange_date(ts)) in full or any(
            a <= ts < b for a, b in spans.get(sym, ())
        ):
            out.add((sym, ts))
    return out


def _blockers(
    *, trades: Sequence[Any], lost: set[BarKey], bar_minutes: int, max_per_day: int,
    rng: random.Random,
) -> dict[BarKey, BarKey]:  # fmt: skip
    """For each lost draw that COLLIDED with a realized trade, that trade's signal
    bar: the trade whose hold covers it (same symbol), else, when its symbol-session
    used up the daily limit, one of that session's trades chosen at random. Draws
    lost for other reasons (sizing, risk bucket, no stop yet) have no blocker."""
    spans = _spans(trades, bar_minutes)
    by_day: dict[tuple[str, date], list[BarKey]] = {}
    for (sym, sig), _ in spans:
        by_day.setdefault((sym, MarketCalendar.exchange_date(sig)), []).append((sym, sig))
    out: dict[BarKey, BarKey] = {}
    for sym, ts in sorted(lost):
        hold = [k for k, ex in spans if k[0] == sym and k[1] <= ts < ex]
        if hold:
            out[(sym, ts)] = hold[0]
            continue
        day = sorted(by_day.get((sym, MarketCalendar.exchange_date(ts)), []))
        if len(day) >= max_per_day:
            out[(sym, ts)] = rng.choice(day)
    return out


def _one_null(  # noqa: PLR0913 - keyword-only internal step
    run: Runner, *, pool: Sequence[BarKey], k: int, bar_minutes: int, rng: random.Random,
    max_rounds: int, max_per_day: int,
) -> tuple[tuple[float, ...], int] | None:  # fmt: skip
    chosen = set(rng.sample(pool, k))
    rest = set(pool) - chosen
    for rnd in range(1, max_rounds + 1):
        picks = frozenset(chosen)
        result, returns = run(_member(picks))
        realized = _signal_bars(result, bar_minutes)
        if not realized <= picks or len(result.trades) != len(realized):
            raise ValueError("a null trade does not map to exactly one drawn entry bar")
        lost = picks - realized
        if not lost:
            return returns, rnd
        # Random tie-break (Phase 4D): the engine keeps the EARLIER of two colliding
        # draws. Pick the survivor of each collision group (a realized trade plus
        # the draws it blocked) uniformly instead; non-survivors leave the pool,
        # exactly as lost draws always did.
        groups: dict[BarKey, list[BarKey]] = {}
        for lo, blocker in _blockers(trades=result.trades, lost=set(lost),
                                     bar_minutes=bar_minutes, max_per_day=max_per_day,
                                     rng=rng).items():  # fmt: skip
            groups.setdefault(blocker, []).append(lo)
        swapped: set[BarKey] = set()
        for r in sorted(groups):
            survivor = rng.choice(sorted([r, *groups[r]]))
            if survivor != r:
                swapped.add(r)
                lost = (lost - {survivor}) | {r}
        chosen -= lost
        kept = [t for t in result.trades if _spans([t], bar_minutes)[0][0] not in swapped]
        rest -= _blocked(kept, rest, bar_minutes, max_per_day)
        need = k - len(chosen)
        if need > len(rest):
            return None  # pool exhausted: cannot reach exactly k trades
        fresh = rng.sample(sorted(rest), need)
        chosen |= set(fresh)
        rest -= set(fresh)
    return None


def simulate_nulls(  # noqa: PLR0913 - keyword-only
    run: Runner,
    *,
    spec: StrategySpec,
    bars_1m: Mapping[str, Sequence[Bar]],
    calendar: MarketCalendar,
    candidate: BacktestResult,
    candidate_returns: Sequence[float],
    settings: NullSettings,
) -> NullResult:
    k = len(candidate.trades)
    if k == 0:
        raise ValueError("candidate has no trades: the null comparison is undefined")
    if len(candidate_returns) < 2:
        raise ValueError("need at least 2 sessions")
    pool = eligible_entry_bars(spec, bars_1m, calendar)
    if k > len(pool):
        raise ValueError(f"candidate has {k} trades but only {len(pool)} eligible entry bars")
    sharpes: list[float] = []
    totals: list[float] = []
    rounds: list[int] = []
    unmatched = 0
    for i in range(settings.n_nulls):
        # Seeded simulation RNG (reproducible from the record), not cryptography.
        rng = random.Random(f"kestrel-null:{settings.seed}:{i}")  # noqa: S311
        got = _one_null(run, pool=pool, k=k, bar_minutes=spec.bar_minutes, rng=rng,
                        max_rounds=settings.max_rounds,
                        max_per_day=spec.max_entries_per_day)  # fmt: skip
        if got is None:
            unmatched += 1
            continue
        returns, rnd = got
        sharpes.append(sharpe_or_zero(returns))
        totals.append(compounded_return(returns))
        rounds.append(rnd)
    return NullResult(
        k_trades=k,
        n_eligible=len(pool),
        candidate_sharpe=sharpe_or_zero(candidate_returns),
        candidate_total_return=compounded_return(candidate_returns),
        null_sharpes=tuple(sharpes),
        null_total_returns=tuple(totals),
        rounds=tuple(rounds),
        n_unmatched=unmatched,
    )
