"""Research-lane diagnostics of the frozen volatility forecasters (audit 2026-12-24, part E).

    uv run python -m kestrel_validation.loss_diagnostics              # full, pre-holdout data
    uv run python -m kestrel_validation.loss_diagnostics --recorded   # committed reports only

NOT A TRIAL AND NOT A GATE. It re-reads models the ladder has already judged, on the same
pre-holdout days, and chooses nothing. No gate, ledger, scorer or job module may import it
(static guard). The full run first reproduces the recorded ladder losses and stops if it
cannot, so it describes the same data.

SEALED HOLDOUT. Three walls, each enough alone: the run stops before loading if any lake
file holds a row dated on or after ``holdout_start`` (it counts such rows, it does not read
their values); the reader's own filter drops such rows; and ``analyse`` refuses a series
with such a day. Tested with made-up rows past the cutoff.

* per-day QLIKE losses, saved as JSON; Diebold-Mariano on their differences
* power of a one-sided 5% test over ``HOLDOUT_DAYS`` sessions, and the 5th percentile of the
  mean improvement: the FAIL line of docs/FORECAST_RULES.md
* bias: the mean of realized over forecast variance. BIAS RULE, fixed before any run: pooled
  mean more than 5% from 1 AND |HAC t| > 1.96. Only then is the optional trial drafted.
* ageing: a fit left alone for up to three years against one refitted every 21 sessions
* ``h001_band`` coverage against what a 20-session estimate alone would cause
* power at the three live checkpoints, with their real alphas, Holm over every registered
  trial and each target's own reference (``live_improvements``, ``checkpoint_power``)
* decay limits: rolling 60-session mean loss, about one false alarm in 504 sessions
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import numpy as np
from scipy import stats as sps

from kestrel_lake.holdout import HoldoutSealedError, load_policy
from kestrel_models import MODELS, DailySeries, FitError
from kestrel_models.forecaster import BANDS, FrozenForecaster, band_variance
from kestrel_validation import ladder
from kestrel_validation.forecast_freeze import freeze_all, load_forecasters
from kestrel_validation.forecast_ledger import AlphaPlan, load_alpha_plan
from kestrel_validation.forecast_scorer import BASELINE, loss_of, outcome_of, truth_of
from kestrel_validation.forecast_stats import TestResult, brier, diebold_mariano, holm, qlike

__all__ = ["Bias", "Coverage", "Power", "ageing", "bias", "checkpoint_power", "coverage",
           "decay_limit", "live_improvements", "power", "power_from_t", "variance_losses",
           "window_only"]  # fmt: skip

REPORTS: Final = Path(__file__).resolve().parents[4] / "config" / "governance" / "ladder_reports"
CONFIG: Final = REPORTS.parents[1]
VOL_MODELS: Final = ("rolling_std", "ewma", "har_rv_log")
PAIRS: Final = (("rolling_std", "ewma"), ("rolling_std", "har_rv_log"), ("ewma", "har_rv_log"))
HOLDOUT_DAYS: Final = 378
YEARS_2: Final = 504
ROLL: Final = 60
BLOCK: Final = 63  # a quarter: volatility regimes stay whole
PATHS: Final = 2000
SEED: Final = 20261224
ALPHA: Final = 0.05
AGES: Final = ((0, 252), (252, 504), (504, 756))  # sessions since the fit
BIAS_SHARE: Final = 0.05
BIAS_T: Final = 1.96

Array = np.ndarray[Any, np.dtype[np.float64]]


def _paths(xs: Sequence[float], length: int, paths: int, seed: int, block: int = BLOCK) -> Array:
    """Circular block resamples of ``xs``, one per row."""
    r, x = np.random.default_rng(seed), np.asarray(xs, dtype=float)
    k = math.ceil(length / block)
    starts = r.integers(0, len(x), size=(paths, k))
    idx = (starts[:, :, None] + np.arange(block)) % len(x)
    out: Array = x[idx.reshape(paths, -1)[:, :length]]
    return out


# ------------------------------------------------------------------ losses
def variance_losses(
    series: Sequence[DailySeries], forecasts: Mapping[str, Sequence[Sequence[float]]], window: int
) -> dict[str, list[float]]:
    """Per day, the QLIKE averaged over symbols. ``forecasts``: model -> one row per symbol."""
    if len({s.days for s in series}) != 1:
        raise FitError("symbols do not share the same sessions")
    rv = [s.rv[window:] for s in series]
    return {m: [math.fsum(qlike(f[i], y[i]) for f, y in zip(fs, rv, strict=True)) / len(rv)
                for i in range(len(rv[0]))] for m, fs in forecasts.items()}  # fmt: skip


@dataclass(frozen=True)
class Power:
    days: int
    power: float  # chance that the one-sided 5% test finds an edge like the research one
    fail_line: float  # 5th percentile of the mean improvement over ``days``


def power(
    base: Sequence[float], model: Sequence[float], days: int = HOLDOUT_DAYS, *,
    paths: int = PATHS, seed: int = SEED,
) -> Power:  # fmt: skip
    """The real test on resampled stretches of the research daily improvement."""
    d = [a - b for a, b in zip(base, model, strict=True)]
    rows = _paths(d, days, paths, seed)
    zero = [0.0] * days
    hits = sum(diebold_mariano(r.tolist(), zero).p < ALPHA for r in rows)
    return Power(days, hits / paths, float(np.quantile(rows.mean(axis=1), ALPHA)))


def power_from_t(t: float, n: int, days: int = HOLDOUT_DAYS) -> float:
    """The same chance from a recorded t alone: a normal approximation, no data."""
    return float(sps.nct.sf(sps.t.isf(ALPHA, days - 1), days - 1, t * math.sqrt(days / n)))


# ------------------------------------------------------------------ live checkpoints
Improvements = dict[str, list[float]]  # "forecaster / target" -> daily gain on its reference


def live_improvements(
    series: Sequence[DailySeries], window: int, *, refreeze: int = 250
) -> tuple[Improvements, int]:
    """The live comparison replayed on research days: every forecaster frozen on the
    ``window`` sessions before, left alone for ``refreeze`` sessions (the longest checkpoint),
    scored by the live scorer's rules against its own live reference. Also returns the
    number of registered trials, tested or not."""
    n, out, trials = len(series[0]), dict[str, list[float]](), 0
    for start in range(window, n, refreeze):
        _, fs = freeze_all([s.slice(start - window, start) for s in series],
                           ("ewma", "har_rv_log"), window)  # fmt: skip
        by_id = {f.forecaster_id: f for f in fs}
        trials = sum(len(f.targets) for f in fs)
        for i in range(start, min(start + refreeze, n)):
            loss: dict[tuple[str, str], float] = {}
            for s in series:
                past, o = s.slice(i - 250, i), outcome_of(s.slice(i - 250, i + 1))
                for f in fs:
                    for t, x in f.forecast(past).items():
                        y = truth_of(o, t, f.vol_cut.get(s.symbol))
                        if y is None:
                            raise FitError(f"{s.symbol} {s.days[i]}: {t} is undefined")
                        key = (f.forecaster_id, t)
                        loss[key] = loss.get(key, 0.0) + loss_of(t)(x, y) / len(series)
            for f in fs:
                for t in f.targets:
                    ref = by_id[BASELINE[t]].forecaster_id
                    if ref != f.forecaster_id:
                        gain = loss[ref, t] - loss[f.forecaster_id, t]
                        out.setdefault(f"{f.forecaster_id} / {t} over {ref}", []).append(gain)
    return out, trials


@dataclass(frozen=True)
class CheckpointPower:
    pair: str
    mean_gain: float
    at: dict[int, float]  # resolved days -> chance of a "yes" at that checkpoint
    any_by_end: float  # chance of a "yes" at one checkpoint or more


def checkpoint_power(
    gains: Mapping[str, Sequence[float]], trials: int, plan: AlphaPlan, *,
    paths: int = PATHS, seed: int = SEED,
) -> list[CheckpointPower]:  # fmt: skip
    """All tests resampled on the same days, then judged exactly as live: one-sided
    Diebold-Mariano on the first n days, Holm over ``trials`` at that checkpoint's alpha,
    a trial without a test counting with p = 1."""
    names = list(gains)
    if len(names) > trials:
        raise FitError("more tests than registered trials")
    x = np.asarray([gains[k] for k in names], dtype=float)
    last = max(c.days for c in plan.checkpoints)
    days = _paths(range(x.shape[1]), last, paths, seed).astype(int)
    zero = [0.0] * last
    yes = np.zeros((len(plan.checkpoints), len(names), paths), dtype=bool)
    for j, idx in enumerate(days):
        rows = x[:, idx]
        for c, cp in enumerate(plan.checkpoints):
            ps = [diebold_mariano(r[: cp.days].tolist(), zero[: cp.days]).p for r in rows]
            ps += [1.0] * (trials - len(names))
            yes[c, :, j] = holm(ps, cp.alpha)[: len(names)]
    return [CheckpointPower(k, float(x[i].mean()),
                            {cp.days: float(yes[c, i].mean())
                             for c, cp in enumerate(plan.checkpoints)},
                            float(yes[:, i].any(axis=0).mean()))
            for i, k in enumerate(names)]  # fmt: skip


# ------------------------------------------------------------------ bias and ageing
@dataclass(frozen=True)
class Bias:
    ratio: float  # mean realized / forecast variance; 1 = unbiased, above 1 = too low
    t: float  # HAC t of (ratio - 1)
    per_symbol: tuple[float, ...]

    @property
    def found(self) -> bool:
        return abs(self.ratio - 1) > BIAS_SHARE and abs(self.t) > BIAS_T


def bias(
    series: Sequence[DailySeries], forecasts: Sequence[Sequence[float]], window: int
) -> Bias:  # fmt: skip
    rows = [[y / f for f, y in zip(fs, s.rv[window:], strict=True)]
            for fs, s in zip(forecasts, series, strict=True)]  # fmt: skip
    day = [math.fsum(x) / len(x) for x in zip(*rows, strict=True)]
    res = diebold_mariano(day, [1.0] * len(day))
    return Bias(1 + res.mean, res.t, tuple(math.fsum(r) / len(r) for r in rows))


def ageing(
    name: str, series: Sequence[DailySeries], fresh: Sequence[Sequence[float]], window: int,
    *, step: int = 126,
) -> dict[str, float]:  # fmt: skip
    """Mean QLIKE cost of an old fit over the regularly refitted one, by age in sessions."""
    m, extra = MODELS[name], dict[tuple[int, int], list[float]]()
    for s, new in zip(series, fresh, strict=True):
        for start in range(window, len(s), step):
            fit = m.fit(s.slice(start - window, start))
            for lo, hi in AGES:
                for i in range(start + lo, min(start + hi, len(s))):
                    old = m.forecast(fit, s.slice(i - window, i))
                    cost = qlike(old, s.rv[i]) - qlike(new[i - window], s.rv[i])
                    extra.setdefault((lo, hi), []).append(cost)
    return {f"{lo}-{hi}": math.fsum(v) / len(v) for (lo, hi), v in sorted(extra.items())}


# ------------------------------------------------------------------ band coverage
@dataclass(frozen=True)
class Coverage:
    band: str
    days: int
    observed: float
    known_sigma: float  # normal returns, true volatility known
    window_only: float  # normal returns, volatility estimated from 20 sessions
    own_returns: float  # the symbols' own returns in random order: window and fat tails


def window_only(k: float, window: int = 20) -> float:
    """r / sqrt(mean of the last ``window`` r^2) is exactly Student t for normal returns."""
    return float(2 * sps.t.cdf(k, window) - 1)


def _inside(ret: Sequence[float], k: float, window: int = 20) -> list[bool]:
    x = np.asarray(ret) ** 2
    csum = np.concatenate([[0.0], np.cumsum(x)])
    v = (csum[window:-1] - csum[: -window - 1]) / window
    return [bool(b) for b in x[window:] <= k * k * v]


def coverage(
    series: Sequence[DailySeries], *, seed: int = SEED, shuffles: int = 50
) -> list[Coverage]:
    r = np.random.default_rng(seed)
    out = []
    for band, k in BANDS.items():
        seen = [b for s in series for b in _inside(s.ret, k)]
        mixed = [b for s in series for _ in range(shuffles)
                 for b in _inside(r.permutation(s.ret).tolist(), k)]  # fmt: skip
        out.append(Coverage(band, len(seen), sum(seen) / len(seen),
                            float(2 * sps.norm.cdf(k) - 1), window_only(k),
                            sum(mixed) / len(mixed)))  # fmt: skip
    return out


# ------------------------------------------------------------------ decay limits
def _alarms(means: Array, limit: float) -> float:
    """Mean alarms per path. After an alarm the next needs ``ROLL`` new sessions."""
    total = 0
    for row in means > limit:
        i = 0
        while i < len(row):
            hit = int(np.argmax(row[i:]))
            if not row[i + hit]:
                break
            total += 1
            i += hit + ROLL
    return total / len(means)


def decay_limit(loss: Sequence[float], *, paths: int = PATHS, seed: int = SEED) -> float:
    """The rolling mean loss that healthy research losses cross about once in two years."""
    p = _paths(loss, YEARS_2 + ROLL - 1, paths, seed)
    c = np.cumsum(np.concatenate([np.zeros((paths, 1)), p], axis=1), axis=1)
    means: Array = (c[:, ROLL:] - c[:, :-ROLL]) / ROLL
    lo, hi = float(means.min()), float(means.max())
    for _ in range(40):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if _alarms(means, mid) > 1 else (lo, mid)
    return hi


def _band_losses(f: FrozenForecaster, series: Sequence[DailySeries]) -> list[float]:
    """Daily Brier loss of the frozen band forecaster. Its calibration saw part of these
    days, so the limit is slightly tight."""
    need = f.min_history
    rows = []
    for s in series:
        row = []
        for i in range(need, len(s)):
            h = s.slice(max(0, i - 250), i)
            p, v = f.forecast(h), band_variance(h)
            row.append(math.fsum(brier(p[t], s.ret[i] ** 2 <= BANDS[t] ** 2 * v) for t in BANDS)
                       / len(BANDS))  # fmt: skip
        rows.append(row)
    return [math.fsum(x) / len(x) for x in zip(*rows, strict=True)]


# ------------------------------------------------------------------ reports
def recorded(kind: str = "variance") -> dict[str, Any]:
    """The newest committed ladder report."""
    out: dict[str, Any] = json.loads(sorted(REPORTS.glob(f"ladder-{kind}-*.json"))[-1].read_text())
    return out


def recorded_lines() -> list[str]:
    """What the committed reports alone can say: no market data is opened."""
    out = ["From the committed ladder report only (no market data opened):"]
    for s in recorded()["steps"]:
        t = s["decided_by"]
        if s["passed"]:
            p = power_from_t(t["t"], t["n"])
            out.append(f"  {s['challenger']} over {s['incumbent']}: mean QLIKE gain "
                       f"{t['mean']:.4f}, DM t={t['t']:.2f}, power over {HOLDOUT_DAYS} "
                       f"sessions {p:.0%} (normal approximation)")  # fmt: skip
    for band, k in BANDS.items():
        out.append(f"  {band}: coverage {2 * sps.norm.cdf(k) - 1:.1%} if volatility were known, "
                   f"{window_only(k):.1%} with a 20-session estimate (normal returns)")  # fmt: skip
    return out


def _check(losses: Mapping[str, Sequence[float]], series: Sequence[DailySeries]) -> None:
    rep = recorded()
    if rep["data_hashes"] != {s.symbol: s.data_hash() for s in series}:
        raise FitError("this is not the data the ladder was judged on")
    for m, xs in losses.items():
        want = rep["losses"][m]["qlike"]
        if not math.isclose(math.fsum(xs) / len(xs), want, rel_tol=1e-9):
            raise FitError(f"{m}: the recorded ladder loss is not reproduced")


def _refuse_sealed_days(series: Sequence[DailySeries]) -> None:
    start = load_policy().holdout_start
    if any(d >= start for s in series for d in s.days):
        raise HoldoutSealedError(f"a series reaches the sealed holdout (from {start})")


def analyse(
    series: Sequence[DailySeries], *, window: int = ladder.WINDOW, paths: int = PATHS,
    check: Callable[[Mapping[str, Sequence[float]], Sequence[DailySeries]], None] = _check,
) -> dict[str, Any]:  # fmt: skip
    _refuse_sealed_days(series)
    f = {m: [ladder.walk(m, s, window).forecasts for s in series] for m in VOL_MODELS}
    losses = variance_losses(series, f, window)
    check(losses, series)
    dm: dict[str, TestResult] = {}
    pw = {}
    for a, b in PAIRS:
        dm[f"{b} over {a}"] = diebold_mariano(losses[a], losses[b])
        pw[f"{b} over {a}"] = power(losses[a], losses[b], paths=paths)
    biases = {m: bias(series, f[m], window) for m in VOL_MODELS}
    rate = [ladder.walk("base_rate", s, window).forecasts for s in series]
    up = [math.fsum(brier(p[i], s.ret[window + i] > 0) for p, s in zip(rate, series, strict=True))
          / len(series) for i in range(len(rate[0]))]  # fmt: skip
    band = next(x for x in load_forecasters(CONFIG) if x.forecaster_id == "h001_band")
    gains, trials = live_improvements(series, window)
    plan = load_alpha_plan()
    live = checkpoint_power(gains, trials, plan, paths=paths)
    limits = {m: decay_limit(losses[m], paths=paths) for m in VOL_MODELS}
    limits["base_rate"] = decay_limit(up, paths=paths)
    if {s.symbol for s in series} == set(band.fits):
        limits["h001_band"] = decay_limit(_band_losses(band, series), paths=paths)
    return {
        "note": "Diagnostics on pre-holdout research data. Not a trial, not a gate.",
        "window": {"first_day": str(series[0].days[window]), "last_day": str(series[0].days[-1])},
        "diebold_mariano": {k: asdict(v) for k, v in dm.items()},
        "power": {k: asdict(v) for k, v in pw.items()},
        "live_checkpoints": {
            "alpha": {c.days: c.alpha for c in plan.checkpoints},
            "trials": trials,
            "tests": [asdict(p) for p in live],
        },
        "bias": {k: {**asdict(v), "found": v.found} for k, v in biases.items()},
        "ageing_har_rv_log": ageing("har_rv_log", series, f["har_rv_log"], window),
        "coverage": [asdict(c) for c in coverage(series)],
        "decay_limits": limits,
        "daily_qlike": {"days": [str(d) for d in series[0].days[window:]], **losses},
    }


def lines(r: Mapping[str, Any]) -> list[str]:
    out = [f"window {r['window']['first_day']}..{r['window']['last_day']}; {r['note']}"]
    for k, t in r["diebold_mariano"].items():
        p = r["power"][k]
        out.append(
            f"{k}: mean QLIKE gain {t['mean']:.4f}, t={t['t']:.2f}, p={t['p']:.4f}; over "
            f"{p['days']} sessions: power {p['power']:.0%}, FAIL below {p['fail_line']:.4f}"
        )
    lc = r["live_checkpoints"]
    plan = ", ".join(f"day {d} alpha {a}" for d, a in lc["alpha"].items())
    out.append(f"power at the live checkpoints ({plan}; Holm over {lc['trials']}), if the live "
               "edge is as large as in research, which is probably too hopeful:")  # fmt: skip
    for p in lc["tests"]:
        at = ", ".join(f"day {d} {v:.0%}" for d, v in p["at"].items())
        out.append(f"  {p['pair']}: gain {p['mean_gain']:+.4f}; {at}; "
                   f"at one or more {p['any_by_end']:.0%}")  # fmt: skip
    for k, b in r["bias"].items():
        out.append(
            f"bias {k}: realized/forecast {b['ratio']:.3f} (t={b['t']:.2f}): "
            f"{'FOUND' if b['found'] else 'not found'}"
        )
    old = ", ".join(f"{k} sessions {v:+.4f}" for k, v in r["ageing_har_rv_log"].items())
    out.append(f"har_rv_log, extra QLIKE of a fit left alone: {old}")
    for c in r["coverage"]:
        out.append(f"{c['band']}: closed inside {c['observed']:.1%}; expected "
                   f"{c['known_sigma']:.1%} with known volatility, {c['window_only']:.1%} from the "
                   f"20-session window alone, "
                   f"{c['own_returns']:.1%} with its own returns shuffled")  # fmt: skip
    out += [f"decay limit {k}: rolling {ROLL}-session loss above {v:.4f}"
            for k, v in r["decay_limits"].items()]  # fmt: skip
    return out


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Diagnostics on research data. Not a trial or gate.")
    ap.add_argument("--recorded", action="store_true", help="committed reports only, no data")
    args = ap.parse_args(argv)
    if args.recorded:
        sys.stdout.write("\n".join(recorded_lines()) + "\n")
        return 0
    ladder.refuse_sealed_rows()
    with ProcessPoolExecutor(len(ladder.SYMBOLS)) as ex:
        series = list(ex.map(ladder.load_daily, ladder.SYMBOLS))
    r = analyse(series)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = ladder.OUT_DIR / f"loss-diagnostics-{stamp}.json"
    path.write_text(json.dumps(r, indent=1) + "\n")
    sys.stdout.write("\n".join([*lines(r), f"per-day losses: {path}"]) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
