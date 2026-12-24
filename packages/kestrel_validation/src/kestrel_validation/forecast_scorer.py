"""Deterministic forecast scorer (Phase 5A.2): resolve, score, test. No LLM.

* ``resolve_due``   writes the outcome of every forecast session once the NEXT session has
  closed and the data is complete. Missing data leaves it unresolved and counted. An
  owner-approved exclusion (data fault) counts as missing; nothing is ever deleted.
* ``score``         per version and target: Brier, log loss, calibration, hit rate vs
  base rate; QLIKE and MSE for ``rv``.
* ``checkpoints``   significance at the planned day counts ONLY, on exactly the first
  60/120/250 resolved days. Diebold-Mariano against the target's reference (forward
  parameters are frozen, so nothing is estimated in the evaluation sample), Holm over
  every version and target registered by then.
* ``record_checkpoints``  writes each verdict to the ledger once. It is never recomputed,
  and a test waits while an earlier forecast session is unresolved, so looking daily
  changes nothing.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Final

from kestrel_core.market_calendar import MarketCalendar
from kestrel_models.base import DailySeries, FitError
from kestrel_models.forecaster import BANDS, FrozenForecaster, Target, band_variance
from kestrel_validation.forecast_ledger import (
    Batch,
    CheckpointRun,
    CheckpointTest,
    ForecastLedger,
    ForecastRefused,
    Inputs,
    Outcome,
    Resolution,
)
from kestrel_validation.forecast_limits import LIMITS
from kestrel_validation.forecast_stats import (
    TestResult,
    brier,
    diebold_mariano,
    holm,
    log_loss,
    qlike,
    squared_error,
)

__all__ = ["CheckpointResult", "Score", "checkpoints", "loss_of", "outcome_of",
           "record_checkpoints", "resolve_due", "score", "truth_of"]  # fmt: skip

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
    done, void, closed = ledger.resolutions(), ledger.void(), ledger.voided()
    want: dict[date, set[str]] = {}
    for b in ledger.batches():
        syms = {s for s in b.values if (s, b.target_session) not in void}
        if syms:
            want.setdefault(b.target_session, set()).update(syms)
    resolved, pending = [], {}
    for day in sorted(set(want) - set(done) - closed):
        s = calendar.session_on(day)
        if s is None or now < ledger.final_at(s):
            continue
        try:
            hist = {sym: inputs(sym, day, ledger.excluded(sym)) for sym in sorted(want[day])}
            wrong = [p for h in hist.values() if (p := LIMITS.problem(h)) is not None]
            if wrong:
                raise FitError(wrong[0])  # an outcome is permanent: never a unit error
        except (FitError, OSError, ValueError, RuntimeError) as exc:
            pending[day] = f"{type(exc).__name__}: {exc}"[:200]
            continue
        try:
            ledger.resolve(actor=actor, resolution=Resolution(
                session=day, outcomes={k: outcome_of(h) for k, h in hist.items()},
                data_hash={k: h.data_hash() for k, h in hist.items()},
            ))  # fmt: skip
        except ForecastRefused:
            if day not in ledger.resolutions():
                raise
            continue  # an overlapping run scored it first
        resolved.append(day)
    return resolved, pending


def truth_of(o: Outcome, t: Target, cut: float | None) -> float | None:
    """The realized value (events as 0/1); None if undefined for that session."""
    if t == "rv":
        return o.rv
    if t == "vol_high":
        return None if cut is None else float(o.rv > cut)
    v = {"up": o.up, "inside_1": o.inside_1, "inside_165": o.inside_165}[t]
    return None if v is None else float(v)


def loss_of(t: Target) -> Callable[[float, float], float]:
    """What a checkpoint compares. The Brier score is the squared error."""
    return qlike if t == "rv" else squared_error


Pairs = dict[date, list[tuple[float, float]]]  # session -> (forecast, truth) per symbol


def _pairs(f: FrozenForecaster, t: Target, batches: Sequence[Batch],
           res: dict[date, Resolution], void: set[tuple[str, date]]) -> Pairs:  # fmt: skip
    out: Pairs = {}
    for b in batches:
        r = res.get(b.target_session)
        if b.version != f.version or r is None:
            continue
        row = [(b.values[s][t], truth_of(r.outcomes[s], t, f.vol_cut.get(s)))
               for s in sorted(b.values) if (s, b.target_session) not in void]  # fmt: skip
        full = [(p, y) for p, y in row if y is not None]
        if full and len(full) == len(row):
            out[b.target_session] = full
    return out


@dataclass(frozen=True)
class Score:
    forecaster_id: str
    version: str
    target: Target
    days: int
    unresolved: int
    excluded: int = 0  # sessions with an excluded symbol: they count as missing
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


def score(ledger: ForecastLedger, *, counts_only: bool = False) -> list[Score]:
    """``counts_only``: days, unresolved and excluded, and no score is computed at all."""
    closed = ledger.voided()  # the exchange never opened: as if never forecast
    batches = [b for b in ledger.batches() if b.target_session not in closed]
    res, void = ledger.resolutions(), ledger.void()
    out = []
    for f in ledger.versions().values():
        issued = {b.target_session for b in batches if b.version == f.version}
        hit = {d for d in issued if any((s, d) in void for s in f.fits)}
        gone = {d for d in issued if all((s, d) in void for s in f.fits)}
        for t in f.targets:
            pairs = _pairs(f, t, batches, res, void)
            py = [x for row in pairs.values() for x in row]
            base = Score(f.forecaster_id, f.version, t, len(pairs),
                         len(issued - set(pairs) - gone), len(hit))  # fmt: skip
            if not py or counts_only:
                out.append(base)
            elif t == "rv":
                out.append(Score(
                    f.forecaster_id, f.version, t, base.days, base.unresolved, base.excluded,
                    qlike=_mean([qlike(p, y) for p, y in py]),
                    mse=_mean([squared_error(p, y) for p, y in py]),
                ))  # fmt: skip
            else:
                freq = _mean([y for _, y in py])
                out.append(Score(
                    f.forecaster_id, f.version, t, base.days, base.unresolved, base.excluded,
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
    first_day: date
    last_day: date


def checkpoints(ledger: ForecastLedger) -> list[CheckpointResult]:
    """Checkpoints reached and not yet recorded. Nothing is tested between or after."""
    closed = ledger.voided()
    batches = [b for b in ledger.batches() if b.target_session not in closed]
    res, versions = ledger.resolutions(), ledger.versions()
    void = ledger.void()
    total = ledger.trial_count()
    done = {(r.days, x.version, x.target) for r in ledger.checkpoint_runs() for x in r.tests}
    first: dict[tuple[str, Target], FrozenForecaster] = {}
    issued: dict[str, set[date]] = {v: set() for v in versions}
    for f in versions.values():
        for t in f.targets:
            first.setdefault((f.forecaster_id, t), f)
    for b in batches:
        issued[b.version].add(b.target_session)
    out: list[CheckpointResult] = []
    for cp in ledger.plan.checkpoints:
        tests: list[tuple[FrozenForecaster, Target, TestResult, list[date]]] = []
        for f in versions.values():
            for t in f.targets:
                ref = first.get((BASELINE[t], t))
                if ref is None or ref.version == f.version or (cp.days, f.version, t) in done:
                    continue
                mine = _pairs(f, t, batches, res, void)
                theirs = _pairs(ref, t, batches, res, void)
                days = sorted(set(mine) & set(theirs))[: cp.days]
                if len(days) < cp.days:
                    continue
                if any(d <= days[-1] and d not in res and not all((s, d) in void for s in f.fits)
                       for d in issued[f.version] & issued[ref.version]):  # fmt: skip
                    continue  # its outcome would change which days are the first ones
                loss = loss_of(t)
                old = [_mean([loss(p, y) for p, y in theirs[d]]) for d in days]
                new = [_mean([loss(p, y) for p, y in mine[d]]) for d in days]
                tests.append((f, t, diebold_mariano(old, new), days))
        # Every pair ever registered is in the family; an untested one has p = 1.
        ps = [r.p for _, _, r, _ in tests] + [1.0] * (total - len(tests))
        ok = holm(ps, cp.alpha)
        out += [CheckpointResult(cp.days, cp.alpha, f.forecaster_id, f.version, t, r, k,
                                 days[0], days[-1])
                for (f, t, r, days), k in zip(tests, ok, strict=False)]  # fmt: skip
    return out


def record_checkpoints(ledger: ForecastLedger, *, actor: str) -> list[CheckpointResult]:
    """Test what is due and write it down, one entry per planned day count."""
    due = checkpoints(ledger)
    out: list[CheckpointResult] = []
    for days, alpha in sorted({(c.days, c.alpha) for c in due}):
        run = CheckpointRun(
            days=days, alpha=alpha, trials=ledger.trial_count(),
            tests=tuple(CheckpointTest(
                forecaster_id=c.forecaster_id, version=c.version, target=c.target,
                first_day=c.first_day, last_day=c.last_day, test=c.result.test,
                mean=c.result.mean, t=c.result.t, p=c.result.p, beats_baseline=c.beats_baseline,
            ) for c in due if c.days == days),
        )  # fmt: skip
        try:
            ledger.record_checkpoint(actor=actor, run=run)
        except ForecastRefused:
            if any(c.days == days for c in checkpoints(ledger)):
                raise
            continue  # an overlapping run recorded it first
        out += [c for c in due if c.days == days]
    return out
