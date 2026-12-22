"""Model ladder: each step must beat the last survivor OUT OF SAMPLE (Phase 5A.2, owner).

    uv run python -m kestrel_validation.ladder [--jobs 4]

Walk-forward on pre-holdout sessions only (the sealed reader refuses the rest). Each
forecast uses parameters fitted on the previous ``WINDOW`` sessions, refitted every
``REFIT`` sessions. If a refit fails, the previous parameters stay and it is counted.

Pass rule (owner, 2026-12-22): one-sided p < 0.05, pooled across symbols.
* nested pairs: Clark-West, on squared error, against cutoffs calibrated by simulation
  for exactly these settings (ladder_calibration.py, config/governance/ladder_cutoffs.json);
* other pairs: Diebold-Mariano with HAC errors, on QLIKE (vol) or Brier (direction).
Two challengers on one rung share the 5% (Holm); if both pass, the lower loss survives.
BIC on the first window only (no evaluation data) may screen out a challenger.

Vol errors are divided by each symbol's mean RV in the first window, so the most
volatile symbol does not decide the pooled squared-error test.

This is research evidence; the forward ledger is the test.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final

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
    clark_west,
    diebold_mariano,
    holm,
    qlike,
)
from kestrel_validation.ladder_calibration import LadderCutoffs, calibrated_p, load_cutoffs

__all__ = ["DIRECTION", "VOLATILITY", "LadderReport", "Walk", "load_daily", "run_ladder", "walk"]

ALPHA: Final = 0.05
WINDOW: Final = 1000
REFIT: Final = 21
VOLATILITY: Final = (
    ("rolling_std",), ("ewma",), ("garch11",), ("gjr_garch", "egarch"), ("har_rv",),
)  # fmt: skip
DIRECTION: Final = (("coin_flip",), ("base_rate",), ("momentum",))
# (small, large): small is large with some parameters fixed. EWMA is GARCH(1,1) with
# omega = 0 and alpha + beta = 1. EGARCH and HAR-RV nest nothing here.
NESTED: Final = frozenset({
    ("ewma", "garch11"), ("ewma", "gjr_garch"), ("garch11", "gjr_garch"),
    ("coin_flip", "base_rate"), ("coin_flip", "momentum"), ("base_rate", "momentum"),
})  # fmt: skip
RESEARCH_LAKE: Final = Path("data/lake")
OUT_DIR: Final = Path("data/forecast_research")
SYMBOLS: Final = ("QQQ", "TLT", "GLD", "XLE")


@dataclass(frozen=True)
class Walk:
    """Out-of-sample forecasts of one model on one symbol."""

    model: str
    symbol: str
    forecasts: tuple[float, ...]
    refits: int
    failed_refits: int
    first_bic: float | None


def walk(name: str, s: DailySeries, window: int = WINDOW, refit: int = REFIT) -> Walk:
    m = MODELS[name]
    if len(s) <= window:
        raise FitError(f"{s.symbol}: {len(s)} sessions, the window alone needs {window}")
    fitted, out, refits, failed = None, [], 0, 0
    bic: float | None = None
    for i in range(window, len(s)):
        past = s.slice(i - window, i)  # session i itself is never visible
        if (i - window) % refit == 0:
            refits += 1
            try:
                fitted = m.fit(past)
            except FitError:
                failed += 1
                if fitted is None:
                    raise
            if i == window and fitted is not None:
                bic = fitted.params.get("bic")
        assert fitted is not None  # noqa: S101 - set or raised above
        out.append(m.forecast(fitted, past))
    return Walk(name, s.symbol, tuple(out), refits, failed, bic)


@dataclass(frozen=True)
class Step:
    incumbent: str
    challenger: str
    decided_by: TestResult | None  # None: screened out by BIC
    passed: bool
    note: str = ""
    p_calibrated: float | None = None  # nested pairs: the p-value the decision used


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
            if _screened(walks[survivor], walks[c]):
                steps.append(Step(survivor, c, None, passed=False, note="worse BIC everywhere"))
            elif (survivor, c) in NESTED:
                cw = clark_west(y, f[survivor], f[c])
                tests.append((c, cw, calibrated_p(cw, cut.pair(survivor, c))))
            else:
                dm = diebold_mariano(main[survivor], main[c])
                tests.append((c, dm, dm.p))
        # Holm shares alpha over the whole rung, screened-out challengers included.
        ps = [p for _, _, p in tests] + [1.0] * (len(rung) - len(tests))
        ok = holm(ps, alpha)
        steps += [Step(survivor, c, t, passed=k,
                       p_calibrated=p if (survivor, c) in NESTED else None)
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
    )  # fmt: skip


def _walk_task(t: tuple[str, DailySeries, int, int]) -> Walk:
    return walk(*t)


def run_ladder(  # noqa: PLR0913 - keyword-only settings
    rungs: Sequence[Sequence[str]], series: Sequence[DailySeries], *,
    window: int = WINDOW, refit: int = REFIT, jobs: int = 1,
    cutoffs: LadderCutoffs | None = None,
) -> LadderReport:  # fmt: skip
    names = [m for r in rungs for m in r]
    tasks = [(m, s, window, refit) for m in names for s in series]
    if jobs > 1:
        with ProcessPoolExecutor(jobs) as ex:
            done = list(ex.map(_walk_task, tasks))
    else:
        done = [_walk_task(t) for t in tasks]
    k = len(series)
    walks = {m: done[i * k : (i + 1) * k] for i, m in enumerate(names)}
    return judge(rungs, walks, series, window=window, refit=refit, cutoffs=cutoffs)


# ------------------------------------------------------------------ real data
def _session(s: SessionSpec) -> Session:
    def utc(t: Any) -> datetime:
        return datetime.combine(s.day, t, tzinfo=EXCHANGE_TZ).astimezone(UTC)

    return Session(day=s.day, open_utc=utc(s.open), close_utc=utc(s.close))


def load_daily(symbol: str, root: Path = RESEARCH_LAKE) -> DailySeries:
    """Every pre-holdout session of ``symbol``, through the sealed reader."""
    last = load_policy().holdout_start - timedelta(days=1)
    sessions = [_session(s) for s in sorted(read_sessions(root), key=lambda s: s.day)]
    bars = load_bars(root, symbol, sessions[0].day, last)
    return daily_series(symbol, bars, load_actions(root, [symbol]), sessions)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Walk-forward model ladder on pre-holdout data.")
    ap.add_argument("--jobs", type=int, default=4)
    args = ap.parse_args(argv)
    load_cutoffs()  # refuse before the slow part, not after it
    leaked = post_holdout_files(RESEARCH_LAKE, load_policy().holdout_start)
    if leaked:
        raise SystemExit(f"REFUSED: the research lake holds sealed rows: {leaked[:3]}")
    with ProcessPoolExecutor(args.jobs) as ex:
        series = list(ex.map(load_daily, SYMBOLS))
    sys.stdout.write(f"data: {RESEARCH_LAKE}, {series[0].days[0]}..{series[0].days[-1]}\n")
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    for rungs in (VOLATILITY, DIRECTION):
        rep = run_ladder(rungs, series, jobs=args.jobs)
        path = OUT_DIR / f"ladder-{rep.kind}-{stamp}.json"
        path.write_text(json.dumps(rep.to_json(), indent=1) + "\n")
        out = [f"{rep.kind}: {rep.first_day}..{rep.last_day}, survivor {rep.survivor} ({path})"]
        for m, ls in rep.losses.items():
            row = " ".join(f"{k}={v:.5f}" for k, v in ls.items())
            out.append(f"  {m:<12} {row} failed_refits={rep.failed_refits[m]}")
        for st in rep.steps:
            t = st.decided_by
            why = st.note if t is None else f"{t.test} t={t.t:.2f} p={t.p:.4f}"
            if st.p_calibrated is not None:
                why += f", calibrated p<={st.p_calibrated:.4g}"
            verdict = "PASS" if st.passed else "fail"
            out.append(f"  {st.incumbent} -> {st.challenger}: {verdict} ({why})")
        sys.stdout.write("\n".join(out) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
