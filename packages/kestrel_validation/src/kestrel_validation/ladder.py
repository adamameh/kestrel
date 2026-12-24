"""Model ladder: each step must beat the last survivor OUT OF SAMPLE (Phase 5A.2, owner).

    uv run python -m kestrel_validation.ladder [--jobs 4]

Walk-forward on pre-holdout sessions only (the sealed reader refuses the rest). Each
forecast uses parameters fitted on the previous ``WINDOW`` sessions, refitted every
``REFIT`` sessions.

Failures never stop the run. Each is recorded (model, symbol, date, reason):
* a failed refit keeps the previous parameters;
* a failed forecast is replaced by the model's own last good one (before the first: the
  window's mean variance, or 0.5), which was knowable at the time, and is scored as is.
A challenger that fails more than ``MAX_FAILED_REFITS`` of its refits or
``MAX_FAILED_FORECASTS`` of its forecasts on ANY symbol fails its step.

Each finished model/symbol walk is saved in data/forecast_research/checkpoints and reused
only for the same data, settings, libraries and code.

Pass rule (owner, 2026-12-22, after the first real run; see docs/DECISIONS.md): every pair
is tested one-sided at 5% on its mean loss difference, QLIKE (vol) or Brier (direction),
pooled across symbols, with HAC errors (the Diebold-Mariano statistic). The challenger's
mean loss must also be lower.
* nested pairs: the statistic is not normal, so its cutoffs are calibrated by simulation
  for exactly these settings (ladder_calibration.py, config/governance/ladder_cutoffs.json);
* other pairs: p < 0.05.
Two challengers on one rung share the 5% (Holm); if both pass, the lower loss survives.
BIC on the first window only (no evaluation data) may screen out a challenger.

Squared errors are reported, never tested. They are divided by each symbol's mean RV in
the first window, so the most volatile symbol does not dominate them.

This is research evidence; the forward ledger is the test.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import kestrel_models
from kestrel_core.market_calendar import EXCHANGE_TZ, Session, SessionSpec
from kestrel_lake.holdout import load_policy
from kestrel_lake.reader import load_actions, load_bars, read_sessions
from kestrel_lake.split import post_holdout_files
from kestrel_models import MODELS, DailySeries, FitError
from kestrel_models.base import library_versions
from kestrel_models.daily import daily_series
from kestrel_validation.forecast_stats import (
    TestResult,
    brier,
    diebold_mariano,
    holm,
    qlike,
)
from kestrel_validation.ladder_calibration import LadderCutoffs, calibrated_p, load_cutoffs

__all__ = [
    "DIRECTION",
    "VOLATILITY",
    "LadderReport",
    "Walk",
    "describe",
    "load_daily",
    "run_ladder",
    "walk",
]

ALPHA: Final = 0.05
WINDOW: Final = 1000
REFIT: Final = 21
MAX_FAILED_REFITS: Final = 0.05  # share, per symbol; fixed before any real result was seen
MAX_FAILED_FORECASTS: Final = 0.01
VOLATILITY: Final = (
    ("rolling_std",), ("ewma",), ("garch11",), ("gjr_garch", "egarch"), ("har_rv",),
    ("har_rv_log",),  # designed after seeing har_rv fail; its own rung, non-nested
)  # fmt: skip
DIRECTION: Final = (("coin_flip",), ("base_rate",), ("momentum",))
# (small, large): small is large with some parameters fixed. EWMA is GARCH(1,1) with
# omega = 0 and alpha + beta = 1. EGARCH and the two HAR models nest nothing here.
NESTED: Final = frozenset({
    ("ewma", "garch11"), ("ewma", "gjr_garch"), ("garch11", "gjr_garch"),
    ("coin_flip", "base_rate"), ("coin_flip", "momentum"), ("base_rate", "momentum"),
})  # fmt: skip
RESEARCH_LAKE: Final = Path("data/lake")
OUT_DIR: Final = Path("data/forecast_research")
SYMBOLS: Final = ("QQQ", "TLT", "GLD", "XLE")


@dataclass(frozen=True)
class Failure:
    model: str
    symbol: str
    day: date  # the session the refit or forecast was for
    stage: str  # "refit" or "forecast"
    reason: str


@dataclass(frozen=True)
class Walk:
    """Out-of-sample forecasts of one model on one symbol."""

    model: str
    symbol: str
    forecasts: tuple[float, ...]
    refits: int
    failed_refits: int
    first_bic: float | None
    failures: tuple[Failure, ...] = ()

    def too_many_failures(self) -> str | None:
        bad = sum(f.stage == "forecast" for f in self.failures)
        if self.failed_refits > MAX_FAILED_REFITS * self.refits:
            return f"{self.symbol}: {self.failed_refits} of {self.refits} refits failed"
        if bad > MAX_FAILED_FORECASTS * len(self.forecasts):
            return f"{self.symbol}: {bad} of {len(self.forecasts)} forecasts failed"
        return None


def walk(name: str, s: DailySeries, window: int = WINDOW, refit: int = REFIT) -> Walk:
    m = MODELS[name]
    if len(s) <= window:
        raise FitError(f"{s.symbol}: {len(s)} sessions, the window alone needs {window}")
    fitted, refits = None, 0
    out: list[float] = []
    bad: list[Failure] = []
    bic: float | None = None
    for i in range(window, len(s)):
        past = s.slice(i - window, i)  # session i itself is never visible
        if (i - window) % refit == 0:
            refits += 1
            try:
                fitted = m.fit(past)
            except (ValueError, ArithmeticError) as exc:  # FitError is a ValueError
                bad.append(Failure(name, s.symbol, s.days[i], "refit", _reason(exc)))
            if i == window and fitted is not None:
                bic = fitted.params.get("bic")
        try:
            if fitted is None:
                raise FitError("no parameters yet")
            out.append(m.forecast(fitted, past))
        except (ValueError, ArithmeticError) as exc:
            bad.append(Failure(name, s.symbol, s.days[i], "forecast", _reason(exc)))
            start = math.fsum(past.rv) / len(past) if m.kind == "variance" else 0.5
            out.append(out[-1] if out else start)
    failed = sum(f.stage == "refit" for f in bad)
    return Walk(name, s.symbol, tuple(out), refits, failed, bic, tuple(bad))


def _reason(exc: Exception) -> str:
    return str(exc) if isinstance(exc, FitError) else f"{type(exc).__name__}: {exc}"


@dataclass(frozen=True)
class Step:
    incumbent: str
    challenger: str
    decided_by: TestResult | None  # None: screened out by BIC or by its failures
    passed: bool
    note: str = ""
    p_calibrated: float | None = None  # nested pairs: the p-value the decision used
    cutoff: float | None = None  # nested pairs: the calibrated 5% cutoff for t


@dataclass(frozen=True)
class LadderReport:
    kind: str
    window: int
    refit: int
    first_day: date
    last_day: date
    losses: dict[str, dict[str, float]]
    steps: list[Step]
    survivor: str
    failed_refits: dict[str, int]
    data_hashes: dict[str, str]
    cutoffs: str  # sha256 of the calibrated cutoffs used
    failures: list[Failure] = field(default_factory=list)
    libraries: dict[str, str] = field(default_factory=library_versions)

    def to_json(self) -> dict[str, Any]:
        out: dict[str, Any] = json.loads(json.dumps(asdict(self), default=str))
        return out


Walks = Mapping[str, Sequence[Walk]]  # model -> one walk per symbol, same symbol order


def _by_day(walks: Sequence[Walk], scale: Sequence[float]) -> list[list[float]]:
    return [[f / k for f, k in zip(day, scale, strict=True)]
            for day in zip(*(w.forecasts for w in walks), strict=True)]  # fmt: skip


def _mean_loss(loss: Callable[[float, float], float], f: list[list[float]],
               y: list[list[float]]) -> list[float]:  # fmt: skip
    return [math.fsum(map(loss, a, b)) / len(b) for a, b in zip(f, y, strict=True)]


def _brier(p: float, y: float) -> float:
    return brier(p, y > 0.5)


def _screened(inc: Sequence[Walk], cha: Sequence[Walk]) -> bool:
    d = [c.first_bic - i.first_bic for i, c in zip(inc, cha, strict=True)
         if i.first_bic is not None and c.first_bic is not None]  # fmt: skip
    return bool(d) and all(x > 0 for x in d)  # worse BIC on every symbol


def judge(  # noqa: PLR0913 - keyword-only settings
    rungs: Sequence[Sequence[str]],
    walks: Walks,
    series: Sequence[DailySeries],
    *,
    window: int = WINDOW,
    refit: int = REFIT,
    alpha: float = ALPHA,
    cutoffs: LadderCutoffs | None = None,
) -> LadderReport:
    cut = cutoffs or load_cutoffs()
    n = len(series[0])
    if (cut.window, cut.refit, cut.symbols) != (window, refit, len(series)) or not (
        0.9 <= n / cut.sessions <= 1.1
    ):
        raise FitError("the ladder's settings differ from the calibrated ones: calibrate again")
    if len({s.days for s in series}) != 1:
        raise FitError("symbols do not share the same sessions")
    vol = MODELS[rungs[0][0]].kind == "variance"
    scale = [math.fsum(s.rv[:window]) / window if vol else 1.0 for s in series]
    outcomes = [s.rv if vol else [float(r > 0) for r in s.ret] for s in series]
    y = [[o[i] / k for o, k in zip(outcomes, scale, strict=True)]
         for i in range(window, len(series[0]))]  # fmt: skip
    f = {m: _by_day(w, scale) for m, w in walks.items()}
    main = {m: _mean_loss(qlike if vol else _brier, v, y) for m, v in f.items()}
    losses = {m: {"qlike" if vol else "brier": math.fsum(v) / len(v)} for m, v in main.items()}
    if vol:
        for m, v in f.items():
            sq = _mean_loss(lambda a, b: (a - b) ** 2, v, y)
            losses[m]["scaled_mse"] = math.fsum(sq) / len(sq)

    survivor, steps = rungs[0][0], []
    for rung in rungs[1:]:
        tests: list[tuple[str, TestResult, float]] = []
        for c in rung:
            why = next(filter(None, (w.too_many_failures() for w in walks[c])), None)
            if why:
                steps.append(Step(survivor, c, None, passed=False, note=f"failures: {why}"))
            elif _screened(walks[survivor], walks[c]):
                steps.append(Step(survivor, c, None, passed=False, note="worse BIC everywhere"))
            else:
                dm = diebold_mariano(main[survivor], main[c])
                nested = (survivor, c) in NESTED
                p = calibrated_p(dm, cut.pair(survivor, c)) if nested else dm.p
                tests.append((c, dm, p if dm.mean > 0 else 1.0))
        # Holm shares alpha over the whole rung, screened-out challengers included.
        ps = [p for _, _, p in tests] + [1.0] * (len(rung) - len(tests))
        ok = holm(ps, alpha)
        steps += [Step(survivor, c, t, passed=k,
                       p_calibrated=p if (survivor, c) in NESTED else None,
                       cutoff=cut.pair(survivor, c).t_05 if (survivor, c) in NESTED else None)
                  for (c, t, p), k in zip(tests, ok, strict=False)]  # fmt: skip
        winners = [c for (c, _, _), k in zip(tests, ok, strict=False) if k]
        if winners:
            survivor = min(winners, key=lambda c: next(iter(losses[c].values())))
    return LadderReport(
        kind="variance" if vol else "prob_up", window=window, refit=refit,
        first_day=series[0].days[window], last_day=series[0].days[-1], losses=losses,
        steps=steps, survivor=survivor,
        failed_refits={m: sum(w.failed_refits for w in ws) for m, ws in walks.items()},
        data_hashes={s.symbol: s.data_hash() for s in series}, cutoffs=cut.sha256(),
        failures=[f for ws in walks.values() for w in ws for f in w.failures],
    )  # fmt: skip


# ------------------------------------------------------------------ checkpoints
def _checkpoint(root: Path, name: str, s: DailySeries, window: int, refit: int) -> Path:
    """The file name hashes everything the walk depends on, code included."""
    m = MODELS[name]
    code = hashlib.sha256()
    for p in (*sorted(Path(kestrel_models.__file__).parent.glob("*.py")), Path(__file__)):
        code.update(p.read_bytes())
    key = json.dumps([m.name, m.revision, m.hyper, s.data_hash(), window, refit,
                      library_versions(), code.hexdigest()], sort_keys=True)  # fmt: skip
    return root / f"{name}-{s.symbol}-{hashlib.sha256(key.encode()).hexdigest()[:24]}.json"


def _read_walk(path: Path) -> Walk | None:
    """None (compute it again) for a missing, torn or altered file."""
    try:
        d = json.loads(path.read_text())
        body = d["walk"]
        if d["sha256"] != hashlib.sha256(json.dumps(body).encode()).hexdigest():
            return None
        bad = tuple(Failure(**{**f, "day": date.fromisoformat(f["day"])})
                    for f in body["failures"])  # fmt: skip
        return Walk(**{**body, "forecasts": tuple(body["forecasts"]), "failures": bad})
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _write_walk(path: Path, w: Walk) -> None:
    body = json.loads(json.dumps(asdict(w), default=str))
    sha = hashlib.sha256(json.dumps(body).encode()).hexdigest()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"sha256": sha, "walk": body}))
    tmp.replace(path)  # whole or not at all


_Task = tuple[str, DailySeries, int, int, Path | None]


def _walk_task(t: _Task) -> tuple[Walk, float | None]:
    """The walk and its seconds (None: taken from a checkpoint)."""
    name, s, window, refit, root = t
    t0 = time.monotonic()
    path = _checkpoint(root, name, s, window, refit) if root else None
    saved = _read_walk(path) if path else None
    if saved is not None:
        return saved, None
    w = walk(name, s, window, refit)
    if path:
        _write_walk(path, w)
    return w, time.monotonic() - t0


def _progress(i: int, n: int, w: Walk, took: float | None) -> None:
    bad = len(w.failures) - w.failed_refits
    how = "from checkpoint" if took is None else f"{took:.0f}s"
    sys.stdout.write(f"[{i}/{n}] {w.model} {w.symbol}: {len(w.forecasts)} forecasts, failed "
                     f"{w.failed_refits}/{w.refits} refits, {bad} forecasts, {how}\n")  # fmt: skip
    sys.stdout.flush()


def run_ladder(  # noqa: PLR0913 - keyword-only settings
    rungs: Sequence[Sequence[str]], series: Sequence[DailySeries], *,
    window: int = WINDOW, refit: int = REFIT, jobs: int = 1,
    cutoffs: LadderCutoffs | None = None, checkpoints: Path | None = None,
    progress: bool = False,
) -> LadderReport:  # fmt: skip
    names = [m for r in rungs for m in r]
    tasks: list[_Task] = [(m, s, window, refit, checkpoints) for m in names for s in series]
    done: dict[int, Walk] = {}

    def finished(i: int, res: tuple[Walk, float | None]) -> None:
        done[i] = res[0]
        if progress:
            _progress(len(done), len(tasks), *res)

    if jobs > 1:
        with ProcessPoolExecutor(jobs) as ex:
            waiting = {ex.submit(_walk_task, t): i for i, t in enumerate(tasks)}
            for fut in as_completed(waiting):
                finished(waiting[fut], fut.result())
    else:
        for i, t in enumerate(tasks):
            finished(i, _walk_task(t))
    k = len(series)
    walks = {m: [done[i * k + j] for j in range(k)] for i, m in enumerate(names)}
    return judge(rungs, walks, series, window=window, refit=refit, cutoffs=cutoffs)


# ------------------------------------------------------------------ real data
def research_session(s: SessionSpec) -> Session:
    def utc(t: Any) -> datetime:
        return datetime.combine(s.day, t, tzinfo=EXCHANGE_TZ).astimezone(UTC)

    return Session(day=s.day, open_utc=utc(s.open), close_utc=utc(s.close))


def load_daily(symbol: str, root: Path = RESEARCH_LAKE) -> DailySeries:
    """Every pre-holdout session of ``symbol``, through the sealed reader."""
    last = load_policy().holdout_start - timedelta(days=1)
    sessions = [research_session(s) for s in sorted(read_sessions(root), key=lambda s: s.day)]
    bars = load_bars(root, symbol, sessions[0].day, last)
    return daily_series(symbol, bars, load_actions(root, [symbol]), sessions)


def describe(st: Step) -> str:
    """One printed line per step."""
    t = st.decided_by
    if t is None:
        why = st.note
    else:
        why = f"mean loss {'lower' if t.mean > 0 else 'NOT lower'} ({t.mean:+.5f}), t={t.t:.2f}"
        if st.cutoff is None:
            why += f", p={t.p:.4f}"
        else:
            side = "above" if t.t > st.cutoff else "below"
            why += f", {side} the calibrated 5% cutoff {st.cutoff:.2f}"
    return f"{st.incumbent} -> {st.challenger}: {'PASS' if st.passed else 'fail'} ({why})"


def refuse_sealed_rows() -> None:
    leaked = post_holdout_files(RESEARCH_LAKE, load_policy().holdout_start)
    if leaked:
        raise SystemExit(f"REFUSED: the research lake holds sealed rows: {leaked[:3]}")


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Walk-forward model ladder on pre-holdout data.")
    ap.add_argument("--jobs", type=int, default=4)
    args = ap.parse_args(argv)
    load_cutoffs()  # refuse before the slow part, not after it
    refuse_sealed_rows()
    sys.stdout.write("loading bars (no output until all four symbols are in)\n")
    sys.stdout.flush()
    with ProcessPoolExecutor(args.jobs) as ex:
        series = list(ex.map(load_daily, SYMBOLS))
    sys.stdout.write(f"data: {RESEARCH_LAKE}, {series[0].days[0]}..{series[0].days[-1]}\n")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    for rungs in (VOLATILITY, DIRECTION):
        rep = run_ladder(rungs, series, jobs=args.jobs, checkpoints=OUT_DIR / "checkpoints",
                         progress=True)  # fmt: skip
        path = OUT_DIR / f"ladder-{rep.kind}-{stamp}.json"
        path.write_text(json.dumps(rep.to_json(), indent=1) + "\n")
        out = [f"{rep.kind}: {rep.first_day}..{rep.last_day}, survivor {rep.survivor} ({path})"]
        for m, ls in rep.losses.items():
            row = " ".join(f"{k}={v:.5f}" for k, v in ls.items())
            out.append(f"  {m:<12} {row} failed_refits={rep.failed_refits[m]}")
        out += [f"  {describe(st)}" for st in rep.steps]
        out += [f"  FAILED {f.stage} {f.model} {f.symbol} {f.day}: {f.reason}"
                for f in rep.failures[:20]]  # fmt: skip
        if len(rep.failures) > 20:
            out.append(f"  ... {len(rep.failures)} failures in all, listed in the report")
        sys.stdout.write("\n".join(out) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
