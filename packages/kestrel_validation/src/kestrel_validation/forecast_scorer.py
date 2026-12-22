"""Deterministic forecast scorer (Phase 5A.2): resolve, score, test. No LLM.

* ``resolve_due``   writes the outcome of every closed, forecast session whose data is
  complete. Missing data leaves it unresolved and counted, never dropped.
* ``score``         per version and target: Brier, log loss, calibration, hit rate vs
  base rate; QLIKE and MSE for ``rv``.
* ``checkpoints``   significance at the planned day counts ONLY, on exactly the first
  60/120/250 resolved days, so looking daily changes nothing. Diebold-Mariano against
  the target's reference (forward parameters are frozen, so nothing is estimated in
  the evaluation sample), Holm over every version and target ever registered.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Final

from kestrel_core.market_calendar import MarketCalendar
from kestrel_models.base import DailySeries, FitError
from kestrel_models.forecaster import BANDS, FrozenForecaster, Target, band_variance
from kestrel_validation.forecast_ledger import (
    Batch,
    ForecastLedger,
    Inputs,
    Outcome,
    Resolution,
)
from kestrel_validation.forecast_stats import (
    TestResult,
    brier,
    diebold_mariano,
    holm,
    log_loss,
    qlike,
    squared_error,
)

__all__ = ["CheckpointResult", "Score", "checkpoints", "outcome_of", "resolve_due", "score"]

# What each target must beat.
BASELINE: Final[dict[Target, str]] = {
    "up": "coin_flip", "inside_1": "h001_band", "inside_165": "h001_band",
    "vol_high": "rolling_std", "rv": "rolling_std",
}  # fmt: skip
BINS: Final = 10


def outcome_of(s: DailySeries) -> Outcome:
    """The last session of ``s``; bands use only the sessions before it."""
    past, ret = s.slice(0, len(s) - 1), s.ret[-1]
    v = band_variance(past)

    def inside(t: Target) -> bool | None:
        return None if math.isnan(v) else abs(ret) <= BANDS[t] * math.sqrt(v)

    return Outcome(ret=ret, rv=s.rv[-1], up=ret > 0, inside_1=inside("inside_1"),
                   inside_165=inside("inside_165"))  # fmt: skip


def resolve_due(
    ledger: ForecastLedger, calendar: MarketCalendar, inputs: Inputs, now: datetime, *, actor: str
) -> tuple[list[date], dict[date, str]]:
    """(sessions resolved now, sessions still unresolved and why)."""
    done = ledger.resolutions()
    want: dict[date, set[str]] = {}
    for b in ledger.batches():
        want.setdefault(b.target_session, set()).update(b.values)
    resolved, pending = [], {}
    for day in sorted(set(want) - set(done)):
        s = calendar.session_on(day)
        if s is None or now < s.close_utc:
            continue
        try:
            hist = {sym: inputs(sym, day) for sym in sorted(want[day])}
        except (FitError, OSError, ValueError, RuntimeError) as exc:
            pending[day] = f"{type(exc).__name__}: {exc}"[:200]
            continue
        ledger.resolve(actor=actor, resolution=Resolution(
            session=day, outcomes={k: outcome_of(h) for k, h in hist.items()},
            data_hash={k: h.data_hash() for k, h in hist.items()},
        ))  # fmt: skip
        resolved.append(day)
    return resolved, pending


def _truth(o: Outcome, t: Target, cut: float | None) -> float | None:
    """The realized value (events as 0/1); None if undefined for that session."""
    if t == "rv":
        return o.rv
    if t == "vol_high":
        return None if cut is None else float(o.rv > cut)
    v = {"up": o.up, "inside_1": o.inside_1, "inside_165": o.inside_165}[t]
    return None if v is None else float(v)


Pairs = dict[date, list[tuple[float, float]]]  # session -> (forecast, truth) per symbol


def _pairs(ledger: ForecastLedger, f: FrozenForecaster, t: Target, batches: Sequence[Batch],
           res: dict[date, Resolution]) -> Pairs:  # fmt: skip
    out: Pairs = {}
    for b in batches:
        r = res.get(b.target_session)
        if b.version != f.version or r is None:
            continue
        row = [(b.values[s][t], _truth(r.outcomes[s], t, ledger.vol_cut.get(s)))
               for s in sorted(b.values)]  # fmt: skip
        full = [(p, y) for p, y in row if y is not None]
        if len(full) == len(row):
            out[b.target_session] = full
    return out


@dataclass(frozen=True)
class Score:
    forecaster_id: str
    version: str
    target: Target
    days: int
    unresolved: int
    brier: float | None = None
    log_loss: float | None = None
    hit_rate: float | None = None
    base_rate: float | None = None  # accuracy of always calling the commoner outcome
    always_up: float | None = None  # hit rate of always "up" (target up only)
    calibration: tuple[tuple[float, float, int], ...] = ()  # (mean p, frequency, n)
    qlike: float | None = None
    mse: float | None = None


def _mean(xs: Sequence[float]) -> float:
    return math.fsum(xs) / len(xs)


def _calibration(py: Sequence[tuple[float, float]]) -> tuple[tuple[float, float, int], ...]:
    bins: dict[int, list[tuple[float, float]]] = {}
    for p, y in py:
        bins.setdefault(min(BINS - 1, int(p * BINS)), []).append((p, y))
    return tuple((_mean([p for p, _ in b]), _mean([y for _, y in b]), len(b))
                 for _, b in sorted(bins.items()))  # fmt: skip


def score(ledger: ForecastLedger) -> list[Score]:
    batches, res = ledger.batches(), ledger.resolutions()
    out = []
    for f in ledger.versions().values():
        issued = {b.target_session for b in batches if b.version == f.version}
        for t in f.targets:
            pairs = _pairs(ledger, f, t, batches, res)
            py = [x for row in pairs.values() for x in row]
            base = Score(f.forecaster_id, f.version, t, len(pairs), len(issued - set(pairs)))
            if not py:
                out.append(base)
            elif t == "rv":
                out.append(Score(
                    f.forecaster_id, f.version, t, base.days, base.unresolved,
                    qlike=_mean([qlike(p, y) for p, y in py]),
                    mse=_mean([squared_error(p, y) for p, y in py]),
                ))  # fmt: skip
            else:
                freq = _mean([y for _, y in py])
                out.append(Score(
                    f.forecaster_id, f.version, t, base.days, base.unresolved,
                    brier=_mean([brier(p, y > 0.5) for p, y in py]),
                    log_loss=_mean([log_loss(p, y > 0.5) for p, y in py]),
                    # p = 0.5 takes no side: half a hit
                    hit_rate=_mean([0.5 if p == 0.5 else float((p > 0.5) == (y > 0.5))
                                    for p, y in py]),
                    base_rate=max(freq, 1 - freq),
                    always_up=freq if t == "up" else None, calibration=_calibration(py),
                ))  # fmt: skip
    return out


@dataclass(frozen=True)
class CheckpointResult:
    days: int
    alpha: float
    forecaster_id: str
    version: str
    target: Target
    result: TestResult
    beats_baseline: bool


def checkpoints(ledger: ForecastLedger) -> list[CheckpointResult]:
    """Every checkpoint reached so far. Nothing is tested between or after them."""
    batches, res, versions = ledger.batches(), ledger.resolutions(), ledger.versions()
    total = ledger.trial_count()
    first: dict[str, FrozenForecaster] = {}
    for f in versions.values():
        first.setdefault(f.forecaster_id, f)
    out: list[CheckpointResult] = []
    for cp in ledger.plan.checkpoints:
        tests: list[tuple[FrozenForecaster, Target, TestResult]] = []
        for f in versions.values():
            for t in f.targets:
                ref = first.get(BASELINE[t])
                if ref is None or ref.version == f.version:
                    continue
                mine = _pairs(ledger, f, t, batches, res)
                theirs = _pairs(ledger, ref, t, batches, res)
                days = sorted(set(mine) & set(theirs))[: cp.days]
                if len(days) < cp.days:
                    continue
                loss = qlike if t == "rv" else squared_error  # Brier is squared error
                a = [_mean([loss(p, y) for p, y in theirs[d]]) for d in days]
                b = [_mean([loss(p, y) for p, y in mine[d]]) for d in days]
                tests.append((f, t, diebold_mariano(a, b)))
        # Every pair ever registered is in the family; an untested one has p = 1.
        ps = [r.p for _, _, r in tests] + [1.0] * (total - len(tests))
        ok = holm(ps, cp.alpha)
        out += [CheckpointResult(cp.days, cp.alpha, f.forecaster_id, f.version, t, r, k)
                for (f, t, r), k in zip(tests, ok, strict=False)]  # fmt: skip
    return out
