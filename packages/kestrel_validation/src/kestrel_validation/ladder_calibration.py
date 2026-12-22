"""Calibrate the ladder's Clark-West cutoffs by simulation (Phase 5A.2, owner).

    uv run python -m kestrel_validation.ladder_calibration [--reps 300] [--jobs 6]
        [--small garch11 --margin 2 --phase 2]   # redo one true model's pairs only

Clark-West's normal critical values pass too many true nulls for volatility models. Here
every nested ladder pair is run on simulated data where the SMALL model is the truth, with
the real ladder's shape: same sessions, window, refits, four pooled symbols, same code.
The cutoff is the t-statistic that only the planned share of nulls exceeds, set ``margin``
standard errors on the safe side, and the largest over the scenarios. A second, fresh set of
simulations then measures the false-pass rate. Simulated data only; reads no lake.

Output: config/governance/ladder_cutoffs.json. The ladder refuses to judge without it, and
``freeze`` refuses a report judged with any other cutoffs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import time
from collections.abc import Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Final

import numpy as np
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from kestrel_models import MODELS, DailySeries, FitError
from kestrel_validation.forecast_stats import TestResult, clark_west

__all__ = ["CUTOFFS_PATH", "LadderCutoffs", "PairCutoff", "calibrated_p", "fast_walk",
           "load_cutoffs", "simulate_null"]  # fmt: skip

CUTOFFS_PATH: Path = (
    Path(__file__).resolve().parents[4] / "config" / "governance" / "ladder_cutoffs.json"
)
SESSIONS: Final = 2377  # daily returns 2016-01-05 .. 2025-06-17
N_SYMBOLS: Final = 4
LEVELS: Final = (0.05, 0.025)  # Holm needs both on a two-challenger rung
RHO: Final = 0.3  # correlation of shocks across symbols
OVERNIGHT: Final = 0.3  # share of daily variance; one squared return, so RV is noisy
# name -> (true model, omega, alpha, beta, tail df or 0 for normal, P(up))
SCENARIOS: Final[dict[str, tuple[str, float, float, float, int, float]]] = {
    "garch_normal": ("garch11", 0.03, 0.10, 0.87, 0, 0.5),
    "garch_fat_tails": ("garch11", 0.02, 0.06, 0.92, 8, 0.5),
    "ewma_normal": ("ewma", 0.0, 0.06, 0.94, 0, 0.5),
    # An exact EWMA process drifts toward zero volatility over nine years, unlike any ETF.
    # This one stays in range. GARCH is true but only just (persistence 0.999), so
    # counting its passes as false can only raise the cutoff.
    "ewma_in_range": ("ewma", 0.001, 0.06, 0.939, 8, 0.5),
    "even_odds": ("coin_flip", 1.0, 0.0, 0.0, 0, 0.5),
    "steady_drift": ("base_rate", 1.0, 0.0, 0.0, 0, 0.53),
}
LARGER: Final = {"ewma": ("garch11", "gjr_garch"), "garch11": ("gjr_garch",),
                 "coin_flip": ("base_rate", "momentum"), "base_rate": ("momentum",)}  # fmt: skip


# ------------------------------------------------------------------ the cutoffs
class PairCutoff(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)
    small: str
    large: str
    reps: int  # per scenario, for the cutoff and again for the check
    margin_se: float  # standard errors on the safe side
    t_05: float
    t_025: float
    raw_false_pass: float = Field(ge=0, le=1)  # fresh nulls, p < 0.05, worst scenario
    false_pass: float = Field(ge=0, le=1)  # fresh nulls, calibrated, worst scenario


class LadderCutoffs(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    window: int
    refit: int
    sessions: int
    symbols: int
    pairs: tuple[PairCutoff, ...]
    note: str

    def pair(self, small: str, large: str) -> PairCutoff:
        for p in self.pairs:
            if (p.small, p.large) == (small, large):
                return p
        raise FitError(f"no calibrated cutoff for {small} -> {large}")

    def sha256(self) -> str:
        blob = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()


def load_cutoffs(path: Path | None = None) -> LadderCutoffs:
    """No default: a missing or invalid file raises, so nothing can pass."""
    path = path or CUTOFFS_PATH
    try:
        return LadderCutoffs.model_validate_json(path.read_text())
    except (OSError, ValidationError) as exc:
        raise FitError(f"ladder cutoffs unusable at {path}: {exc}") from exc


def calibrated_p(r: TestResult, c: PairCutoff) -> float:
    """The smallest calibrated level this statistic reaches; never below its raw p."""
    level = 0.025 if r.t > c.t_025 else 0.05 if r.t > c.t_05 else 1.0
    return max(level, r.p)


# ------------------------------------------------------------------ simulation
def simulate_null(scenario: str, seed: Sequence[int], n: int = SESSIONS) -> list[DailySeries]:
    """Four symbols whose true model is the scenario's: E[RV | past] follows it exactly."""
    _, omega, alpha, beta, df, p_up = SCENARIOS[scenario]
    g = np.random.default_rng(list(seed))
    k = N_SYMBOLS

    def shocks() -> Any:
        return math.sqrt(RHO) * g.standard_normal((n, 1)) + math.sqrt(1 - RHO) * (
            g.standard_normal((n, k)))  # fmt: skip

    night, day_ = shocks(), shocks()
    noise = g.chisquare(78, (n, k)) / 78
    # A random day scale with mean 1 gives Student-t returns without changing E[RV].
    tail = (df - 2) / g.chisquare(df, (n, k)) if df else np.ones((n, k))
    drift = 0.0 if p_up == 0.5 else 0.0753  # P(N(0.0753, 1) > 0) = 0.53
    v, ret, rv = np.ones(k), np.empty((n, k)), np.empty((n, k))
    for i in range(n):
        s = v * tail[i]
        ret[i] = drift + np.sqrt(s) * (
            math.sqrt(OVERNIGHT) * night[i] + math.sqrt(1 - OVERNIGHT) * day_[i])  # fmt: skip
        rv[i] = s * (OVERNIGHT * night[i] ** 2 + (1 - OVERNIGHT) * noise[i])
        v = omega + alpha * ret[i] ** 2 + beta * v
    days = tuple(date(2010, 1, 1) + timedelta(i) for i in range(n))
    return [DailySeries(f"S{j}", days, tuple(ret[:, j].tolist()), tuple(rv[:, j].tolist()))
            for j in range(k)]  # fmt: skip


def _linear(name: str, p: Mapping[str, float], ret: Any, i: int, window: int) -> float:
    """The GARCH-type recursion over ret[i-window:i] in closed form."""
    x = ret[i - window : i]
    if name == "ewma":
        beta, omega, start = 0.94, 0.0, float(np.mean(x[:20] ** 2))
        a: Any = 0.06
    else:
        beta, omega, start = p["beta"], p["omega"], p["v0"]
        a = p["alpha"] + (p["gamma"] * (x < 0) if name == "gjr_garch" else 0.0)
    w = beta ** np.arange(window - 1, -1, -1)
    return float(beta**window * start + np.dot(w, omega + a * x * x))


def fast_walk(name: str, s: DailySeries, window: int, refit: int) -> tuple[float, ...]:
    """``ladder.walk``'s forecasts (a test compares them), quicker for linear models."""
    m, ret = MODELS[name], np.asarray(s.ret)
    fitted, out = None, []
    for i in range(window, len(s)):
        if (i - window) % refit == 0:
            try:
                fitted = m.fit(s.slice(i - window, i))
            except FitError:
                if fitted is None:
                    raise
        assert fitted is not None  # noqa: S101 - set or raised above
        if name in ("ewma", "garch11", "gjr_garch"):
            out.append(_linear(name, fitted.params, ret, i, window))
        else:
            out.append(m.forecast(fitted, s.slice(i - window, i)))
    return tuple(out)


def _one(task: tuple[str, int, int, int, int]) -> tuple[str, int, dict[str, tuple[float, float]]]:
    """One simulated null: (t, raw p) of every larger model against the true one."""
    scenario, phase, rep, window, refit = task
    small = SCENARIOS[scenario][0]
    series = simulate_null(scenario, (20261222, phase, list(SCENARIOS).index(scenario), rep))
    vol = MODELS[small].kind == "variance"
    scale = [math.fsum(s.rv[:window]) / window if vol else 1.0 for s in series]
    out = [s.rv if vol else [float(r > 0) for r in s.ret] for s in series]
    y = [[o[i] / k for o, k in zip(out, scale, strict=True)] for i in range(window, SESSIONS)]

    def forecasts(name: str) -> list[list[float]]:
        ws = [fast_walk(name, s, window, refit) for s in series]
        return [[f / k for f, k in zip(row, scale, strict=True)] for row in zip(*ws, strict=True)]

    try:
        base = forecasts(small)
        res = {big: clark_west(y, base, forecasts(big)) for big in LARGER[small]}
    except FitError:  # the real ladder would stop here, so it could not pass anything
        return scenario, phase, {}
    return scenario, phase, {k: (r.t, r.p) for k, r in res.items()}


def _cutoff(ts: Sequence[float], level: float, margin: float) -> float:
    """Exceeded by at most ``level`` of the nulls, less ``margin`` standard errors."""
    n = len(ts)
    allowed = max(0, math.floor(n * level - margin * math.sqrt(n * level * (1 - level))))
    return sorted(ts, reverse=True)[allowed]


def main(argv: Sequence[str] | None = None) -> int:
    from kestrel_validation.ladder import REFIT, WINDOW  # noqa: PLC0415 - it imports this module

    ap = argparse.ArgumentParser(description="Calibrate the ladder's Clark-West cutoffs.")
    ap.add_argument("--reps", type=int, default=300)
    ap.add_argument("--jobs", type=int, default=6)
    ap.add_argument("--margin", type=float, default=1.0)
    ap.add_argument("--small", choices=sorted(LARGER), help="redo only this true model's pairs")
    ap.add_argument("--phase", type=int, default=0, help="first of two seed sets; even")
    ap.add_argument("--out", type=Path, default=CUTOFFS_PATH)
    args = ap.parse_args(argv)
    phases = (args.phase, args.phase + 1)
    kept = [p for p in load_cutoffs(args.out).pairs if p.small != args.small] if args.small else []
    run = [s for s, v in SCENARIOS.items() if args.small in (None, v[0])]
    t0 = time.monotonic()
    tasks = [(s, phase, r, WINDOW, REFIT)
             for r in range(args.reps) for phase in phases for s in run]  # fmt: skip
    got: dict[tuple[str, str, int], dict[str, list[tuple[float, float]]]] = {}
    failed = 0
    with ProcessPoolExecutor(args.jobs) as ex:
        for i, (s, phase, res) in enumerate(ex.map(_one, tasks, chunksize=4), start=1):
            failed += not res
            for big, tp in res.items():
                got.setdefault((SCENARIOS[s][0], big, phase), {}).setdefault(s, []).append(tp)
            if i % 240 == 0:
                sys.stdout.write(f"{i}/{len(tasks)} {time.monotonic() - t0:.0f}s\n")
                sys.stdout.flush()
    pairs = kept
    for small, bigs in LARGER.items():
        if args.small not in (None, small):
            continue
        for big in bigs:
            cal = [[t for t, _ in v] for v in got[small, big, phases[0]].values()]
            fresh = got[small, big, phases[1]]
            c = PairCutoff(small=small, large=big, reps=args.reps, margin_se=args.margin,
                           t_05=max(_cutoff(v, 0.05, args.margin) for v in cal),
                           t_025=max(_cutoff(v, 0.025, args.margin) for v in cal), raw_false_pass=0,
                           false_pass=0)  # fmt: skip

            def rate(v: list[tuple[float, float]], cut: float | None) -> float:
                return sum(p <= 0.05 and (cut is None or t > cut) for t, p in v) / len(v)

            c = c.model_copy(update={
                "raw_false_pass": max(rate(v, None) for v in fresh.values()),
                "false_pass": max(rate(v, c.t_05) for v in fresh.values()),
            })  # fmt: skip
            pairs.append(c)
            detail = " ".join(f"{s}: raw {rate(v, None):.3f} cal {rate(v, c.t_05):.3f} n={len(v)}"
                              for s, v in fresh.items())  # fmt: skip
            sys.stdout.write(f"{small} -> {big}: t05={c.t_05:.3f} t025={c.t_025:.3f} | {detail}\n")
    note = (
        "Clark-West cutoffs for the model ladder (owner's method, 2026-12-22): simulated true "
        "nulls with the ladder's own shape; false_pass is measured on fresh simulations. "
        "Written by kestrel_validation.ladder_calibration; do not edit by hand."
    )
    cut = LadderCutoffs(window=WINDOW, refit=REFIT, sessions=SESSIONS, symbols=N_SYMBOLS,
                        pairs=tuple(pairs), note=note)  # fmt: skip
    args.out.write_text(cut.model_dump_json(indent=2) + "\n")
    sys.stdout.write(f"simulations without a fit: {failed}; {time.monotonic() - t0:.0f}s\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
