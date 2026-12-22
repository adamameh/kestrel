"""The promotion gates as pure functions (Phase 4D). Each returns a GateResult.

No I/O, no ledger writes: ``promotion.evaluate_candidate`` gathers the verified
inputs (ledger entries, replayed returns) and calls these. A gate whose evidence is
missing, failed, inconsistent or produced with weaker settings than the owner's
config is CANNOT_EVALUATE, never PASS. ``guarded`` turns any exception into
CANNOT_EVALUATE with the error text, so a bug fails closed.

Conventions: returns are per session (P&L over equity at the session start), as in
the trial registry. "Full year" means the run window covers the calendar's first
and last session of that year. Year P&L is the SUM of its session returns (an
additive share, so "best year share" is well defined); only full years count.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import TypeGuard

from pydantic import JsonValue

from kestrel_core.errors import CalendarDataError
from kestrel_core.market_calendar import MarketCalendar
from kestrel_validation.dsr import DsrReport
from kestrel_validation.gates import GateConfig, GateResult, Status
from kestrel_validation.pbo import pbo
from kestrel_validation.regimes import RegimeConfig
from kestrel_validation.selection import ReturnMatrix
from kestrel_validation.stats import max_drawdown, mean, sharpe
from kestrel_validation.trials import RobustnessBody, TrialBody

__all__ = [
    "SymbolDayReturns",
    "TradeKey",
    "corr",
    "effective_trades",
    "gate_correlation",
    "gate_cost",
    "gate_dsr",
    "gate_holdout_cost",
    "gate_holdout_drawdown",
    "gate_holdout_sharpe",
    "gate_holdout_trades",
    "gate_independent_trades",
    "gate_monte_carlo",
    "gate_null_drop_rate",
    "gate_nulls",
    "gate_pbo",
    "gate_perturbation",
    "gate_regimes",
    "gate_years",
    "guarded",
    "year_stats",
]

PASS, FAIL, CE = Status.PASS, Status.FAIL, Status.CANNOT_EVALUATE
TradeKey = tuple[str, date]  # (symbol, exchange date of the signal bar)
SymbolDayReturns = Mapping[str, Mapping[date, float]]  # symbol -> session -> open-to-close
_TOL = 1e-9


def _r(name: str, status: Status, value: JsonValue = None, threshold: JsonValue = None,
       detail: str = "", **inputs: JsonValue) -> GateResult:  # fmt: skip
    return GateResult(name=name, status=status, value=_finite(value), threshold=threshold,
                      inputs={k: _finite(v) for k, v in inputs.items()},
                      detail=detail[:500])  # fmt: skip


def _finite(v: JsonValue) -> JsonValue:
    if isinstance(v, float) and not math.isfinite(v):
        return None
    if isinstance(v, list):
        return [_finite(x) for x in v]
    if isinstance(v, dict):
        return {k: _finite(x) for k, x in v.items()}
    return v


def _is_num(v: object) -> TypeGuard[float]:
    """A real number from the ledger: bool is NOT a number here (test-writer
    finding: False read as 0.0, the best value, passed gates)."""
    return isinstance(v, float | int) and not isinstance(v, bool) and math.isfinite(v)


def _is_int(v: object) -> TypeGuard[int]:
    return isinstance(v, int) and not isinstance(v, bool)


def guarded(name: str, fn: Callable[[], GateResult]) -> GateResult:
    """Run one gate; any exception is CANNOT_EVALUATE (fail closed)."""
    try:
        return fn()
    except Exception as exc:  # noqa: BLE001 - a gate bug must never pass a candidate
        return _r(name, CE, detail=f"error: {type(exc).__name__}: {exc}")


def _close(a: float | None, b: float | None) -> bool:
    if a is None or b is None:
        return a is b
    return math.isclose(a, b, rel_tol=_TOL, abs_tol=1e-12)


def _rob_missing(name: str, body: RobustnessBody | None, test: str) -> GateResult | None:
    if body is None:
        return _r(name, CE, detail=f"no {test} robustness run in the ledger for this candidate")
    if body.status != "ok":
        return _r(name, CE, detail=f"{test} run failed: {body.error or 'error'}")
    return None


# ------------------------------------------------------------------ in-sample
def gate_dsr(report: DsrReport, cfg: GateConfig) -> GateResult:
    """Conservative DSR: the lower of the family DSR and the global DSR."""
    v = report.conservative_dsr
    return _r("dsr", PASS if v >= cfg.dsr_min else FAIL, v, cfg.dsr_min,
              sharpe=report.sharpe, n_obs=report.n_obs, skew=report.skew,
              kurtosis=report.kurtosis, family_trials=report.family.n_trials,
              family_dsr=report.family.dsr, global_trials=report.global_.n_trials,
              global_dsr=report.global_.dsr)  # fmt: skip


def gate_pbo(
    matrix: ReturnMatrix,
    cfg: GateConfig,
    candidate: str | None = None,
    proposed: frozenset[str] = frozenset(),
) -> GateResult:
    """PBO over every spec the family ran, re-run on the candidate's window (owner:
    research cannot pick the set; fewer than ``pbo_min_variants`` = CANNOT_EVALUATE).
    Reviewer (4D): a replay with no variance (no trades, or flat) is filler that
    makes the candidate look best for free; it is left out and not counted.
    Owner (4D): at least ``pbo_min_proposed`` of the counted variants must be
    independently proposed specs (never recorded as a perturbation variant), so a
    family cannot reach the floor with one idea and its sweep."""
    flat = sorted(k for k, r in matrix.items()
                  if k != candidate and (len(set(r)) <= 1))  # fmt: skip
    matrix = {k: r for k, r in matrix.items() if k not in flat}
    if len(matrix) < cfg.pbo_min_variants:
        return _r("pbo", CE, threshold=cfg.pbo_max, n_variants=len(matrix),
                  n_flat_excluded=len(flat),
                  detail=f"{len(matrix)} family variants < {cfg.pbo_min_variants}"
                         f" ({len(flat)} flat replays excluded)")  # fmt: skip
    n_prop = len(proposed & matrix.keys())
    if n_prop < cfg.pbo_min_proposed:
        return _r("pbo", CE, threshold=cfg.pbo_max, n_variants=len(matrix),
                  n_proposed=n_prop, n_flat_excluded=len(flat),
                  detail=f"{n_prop} independently proposed specs < "
                         f"{cfg.pbo_min_proposed}")  # fmt: skip
    res = pbo(matrix, n_blocks=cfg.pbo_blocks)
    return _r("pbo", PASS if res.pbo <= cfg.pbo_max else FAIL, res.pbo, cfg.pbo_max,
              n_variants=res.n_variants, n_blocks=res.n_blocks, n_flat_excluded=len(flat),
              n_proposed=n_prop,
              dropped_sessions=res.dropped_sessions,
              variants=list[JsonValue](sorted(matrix)))  # fmt: skip


def gate_cost(stressed: TrialBody | None, starting_equity: Decimal, cfg: GateConfig) -> GateResult:
    """Positive net expectancy per trade and positive total at ``cost_stress`` x."""
    th = f"> 0 at {cfg.cost_stress}x"
    if stressed is None or stressed.status != "ok" or stressed.metrics is None:
        return _r("cost_stress", CE, threshold=th,
                  detail=f"no ok {cfg.cost_stress}x trial of the candidate")  # fmt: skip
    m = stressed.metrics
    net = m.ending_equity - starting_equity
    if m.n_trades == 0:
        return _r("cost_stress", CE, threshold=th, detail="no trades at stressed costs")
    exp = net / m.n_trades
    ok = net > 0 and exp > 0
    return _r("cost_stress", PASS if ok else FAIL, str(exp), th, net_pnl=str(net),
              n_trades=m.n_trades, stress=stressed.stress,
              returns_sha256=m.returns_sha256)  # fmt: skip


def corr(a: Sequence[float], b: Sequence[float]) -> float | None:
    """Pearson correlation; None when either side has no variance."""
    if len(a) != len(b) or len(a) < 2:
        raise ValueError("need two equal series of length >= 2")
    ma, mb = mean(a), mean(b)
    sa = math.fsum((x - ma) ** 2 for x in a)
    sb = math.fsum((y - mb) ** 2 for y in b)
    if sa == 0 or sb == 0:
        return None
    return math.fsum((x - ma) * (y - mb) for x, y in zip(a, b, strict=True)) / math.sqrt(sa * sb)


def effective_trades(
    trades: Sequence[TradeKey],
    buckets: Mapping[str, str],
    symbol_returns: SymbolDayReturns,
    min_corr_sessions: int,
) -> tuple[int, float, dict[str, float]]:
    """(bucket-collapsed count, correlation-based effective N, pairwise rho used).

    Bucket count: per session, the number of distinct risk buckets traded (a
    symbol with no bucket is its own). Correlation N: per session, n trades with
    mean pairwise correlation rho count n / (1 + (n - 1) rho). Two trades on the
    same symbol have rho 1; a pair of symbols with fewer than ``min_corr_sessions``
    common sessions counts as rho 1, and negative rho is floored at 0 (both
    conservative)."""
    by_day: dict[date, list[str]] = {}
    for sym, d in trades:
        by_day.setdefault(d, []).append(sym)
    cache: dict[tuple[str, str], float] = {}

    def rho(a: str, b: str) -> float:
        if a == b:
            return 1.0
        key = (min(a, b), max(a, b))
        if key not in cache:
            ra, rb = symbol_returns.get(key[0], {}), symbol_returns.get(key[1], {})
            common = sorted(set(ra) & set(rb))
            c = None
            if len(common) >= min_corr_sessions:
                c = corr([ra[d] for d in common], [rb[d] for d in common])
            cache[key] = 1.0 if c is None else max(0.0, c)
        return cache[key]

    bucket_n, corr_n = 0, 0.0
    for syms in by_day.values():
        bucket_n += len({buckets.get(s, f"symbol:{s}") for s in syms})
        n = len(syms)
        if n == 1:
            corr_n += 1.0
            continue
        pairs = [rho(syms[i], syms[j]) for i in range(n) for j in range(i + 1, n)]
        rbar = math.fsum(pairs) / len(pairs)
        corr_n += n / (1 + (n - 1) * rbar)
    return bucket_n, corr_n, {f"{a}|{b}": v for (a, b), v in sorted(cache.items())}


def gate_independent_trades(
    trades: Sequence[TradeKey],
    buckets: Mapping[str, str],
    symbol_returns: SymbolDayReturns,
    cfg: GateConfig,
) -> GateResult:
    """Owner: the SMALLER of the bucket-collapsed count and the correlation N."""
    bucket_n, corr_n, rhos = effective_trades(trades, buckets, symbol_returns,
                                              cfg.min_corr_sessions)  # fmt: skip
    n = min(float(bucket_n), corr_n)
    return _r("independent_trades", PASS if n >= cfg.min_independent_trades else FAIL, n,
              cfg.min_independent_trades, n_trades=len(trades), bucket_collapsed=bucket_n,
              correlation_effective=corr_n, pair_rho=dict[str, JsonValue](rhos))  # fmt: skip


def gate_monte_carlo(  # noqa: PLR0911 - one CANNOT_EVALUATE per kind of bad evidence
    boot: RobustnessBody | None, returns: Sequence[float], cfg: GateConfig
) -> GateResult:
    """p95 max drawdown of the block bootstrap, worst over the owner's block sizes,
    within the bound. The ledger run must use those blocks, enough paths, and the
    candidate's own series (observed drawdown matches)."""
    name = "monte_carlo_drawdown"
    if (miss := _rob_missing(name, boot, "bootstrap")) is not None:
        return miss
    assert boot is not None  # noqa: S101 - narrowed by _rob_missing
    rows = [b for b in boot.summary.get("blocks", [])  # type: ignore[union-attr]
            if isinstance(b, dict)]  # fmt: skip
    keys = [b.get("block") for b in rows]
    if len(set(keys)) != len(keys):  # ambiguous evidence (test-writer finding)
        return _r(name, CE, threshold=cfg.mc_max_drawdown, detail="duplicate block sizes")
    blocks = {b["block"]: b for b in rows}
    missing = [b for b in cfg.mc_block_sizes if b not in blocks]
    if missing:
        return _r(name, CE, threshold=cfg.mc_max_drawdown,
                  detail=f"bootstrap lacks block sizes {missing}")  # fmt: skip
    observed = max_drawdown(returns)
    p95s: dict[str, JsonValue] = {}
    for b in cfg.mc_block_sizes:
        row = blocks[b]
        paths = row.get("n_paths")
        if not _is_int(paths) or paths < cfg.mc_min_paths:
            return _r(name, CE, threshold=cfg.mc_max_drawdown,
                      detail=f"block {b}: {paths} paths < {cfg.mc_min_paths}")  # fmt: skip
        obs = row.get("observed_max_drawdown")
        if not _is_num(obs) or not _close(float(obs), observed):
            return _r(name, CE, detail="bootstrap was not run on the candidate's returns")
        dd = row.get("max_drawdown")
        p95 = dd.get("p95") if isinstance(dd, dict) else None
        if not _is_num(p95):
            return _r(name, CE, detail=f"block {b}: no p95 drawdown")
        p95s[str(b)] = float(p95)
    worst = max(float(v) for v in p95s.values())  # type: ignore[arg-type]
    return _r(name, PASS if worst <= cfg.mc_max_drawdown else FAIL, worst,
              cfg.mc_max_drawdown, p95_by_block=p95s, observed_max_drawdown=observed,
              result_sha256=boot.result_sha256)  # fmt: skip


def _year_bounds(calendar: MarketCalendar, year: int) -> tuple[date, date] | None:
    """First and last session of ``year``; None if the calendar cannot say."""
    first = last = None
    d, end = date(year, 1, 1), date(year, 12, 31)
    while d <= end:
        try:
            if calendar.session_on(d) is not None:
                first = first or d
                last = d
        except CalendarDataError:
            return None
        d += timedelta(days=1)
    return None if first is None or last is None else (first, last)


def year_stats(
    sessions: Sequence[date], returns: Sequence[float], calendar: MarketCalendar
) -> dict[int, float]:
    """Sum of session returns per FULL calendar year in the window."""
    if len(sessions) != len(returns) or not sessions:
        raise ValueError("sessions and returns must be non-empty and aligned")
    out: dict[int, float] = {}
    for y in sorted({d.year for d in sessions}):
        b = _year_bounds(calendar, y)
        if b is None or sessions[0] > b[0] or sessions[-1] < b[1]:
            continue
        out[y] = math.fsum(r for d, r in zip(sessions, returns, strict=True) if d.year == y)
    return out


def gate_years(
    sessions: Sequence[date], returns: Sequence[float], calendar: MarketCalendar,
    cfg: GateConfig,
) -> GateResult:  # fmt: skip
    """No single year carries the result."""
    ys = year_stats(sessions, returns, calendar)
    th: dict[str, JsonValue] = {"min_full_years": cfg.min_full_years,
                                "min_positive_year_share": cfg.min_positive_year_share,
                                "max_best_year_share": cfg.max_best_year_share}  # fmt: skip
    by_year: dict[str, JsonValue] = {str(y): v for y, v in ys.items()}
    if len(ys) < cfg.min_full_years:
        return _r("years", CE, len(ys), th, by_year=by_year,
                  detail=f"{len(ys)} full years < {cfg.min_full_years}")  # fmt: skip
    net = math.fsum(ys.values())
    best = max(ys.values())
    pos_share = sum(v > 0 for v in ys.values()) / len(ys)
    ex_best = net - best
    best_share = best / net if net > 0 else None
    fails = []
    if pos_share < cfg.min_positive_year_share:
        fails.append(f"positive years {pos_share:.2f} < {cfg.min_positive_year_share}")
    if ex_best <= 0:
        fails.append("net without the best year is not positive")
    if best_share is None or best_share > cfg.max_best_year_share:
        fails.append(f"best year share {best_share} > {cfg.max_best_year_share}")
    return _r("years", FAIL if fails else PASS,
              {"positive_share": pos_share, "best_share": best_share, "ex_best": ex_best},
              th, by_year=by_year, n_full_years=len(ys), net=net,
              detail="; ".join(fails))  # fmt: skip


def gate_nulls(null: RobustnessBody | None, candidate_sharpe: float, cfg: GateConfig) -> GateResult:
    """Beats the random-entry nulls: p <= null_p_max over >= null_min_n COMPLETED
    nulls (request extra to allow for drops)."""
    name = "random_entry_nulls"
    if (miss := _rob_missing(name, null, "null")) is not None:
        return miss
    assert null is not None  # noqa: S101
    s = null.summary
    rate = s.get("drop_rate")
    if not _is_num(rate) or not 0 <= rate <= cfg.null_drop_rate_max:
        # Owner: too many unmatched nulls = cannot evaluate, so p is not judged.
        return _r(name, CE, threshold=cfg.null_p_max, drop_rate=rate,
                  detail="null drop rate n/a or above the limit: p not judged")  # fmt: skip
    p, done = s.get("p_value_sharpe"), s.get("n_completed")
    if not _is_int(done) or done < cfg.null_min_n:
        return _r(name, CE, threshold=cfg.null_p_max, n_completed=done,
                  detail=f"{done} completed nulls < {cfg.null_min_n}")  # fmt: skip
    cs = s.get("candidate_sharpe")
    if not _is_num(cs) or not _close(float(cs), candidate_sharpe):
        return _r(name, CE, detail="null run's candidate Sharpe differs from the candidate")
    if not _is_num(p):
        return _r(name, CE, detail="no null p-value")
    return _r(name, PASS if p <= cfg.null_p_max else FAIL, float(p), cfg.null_p_max,
              n_completed=done, null_sharpe_p95=s.get("null_sharpe_p95"),
              seed=null.params.get("seed"), result_sha256=null.result_sha256)  # fmt: skip


def gate_null_drop_rate(null: RobustnessBody | None, cfg: GateConfig) -> GateResult:
    """Owner (4C follow-up): above the limit, or None, is CANNOT_EVALUATE, never pass."""
    name = "null_drop_rate"
    if (miss := _rob_missing(name, null, "null")) is not None:
        return miss
    assert null is not None  # noqa: S101
    rate = null.summary.get("drop_rate")
    if not _is_num(rate) or rate < 0:
        return _r(name, CE, threshold=cfg.null_drop_rate_max, detail="drop rate n/a")
    ok = rate <= cfg.null_drop_rate_max
    return _r(name, PASS if ok else CE, float(rate), cfg.null_drop_rate_max,
              n_unmatched=null.summary.get("n_unmatched"),
              detail="" if ok else "too many unmatched nulls: cannot evaluate")  # fmt: skip


def gate_perturbation(pert: RobustnessBody | None, cfg: GateConfig) -> GateResult:
    name = "perturbation"
    if (miss := _rob_missing(name, pert, "perturbation")) is not None:
        return miss
    assert pert is not None  # noqa: S101
    s = pert.summary
    cliff = pert.params.get("cliff_threshold")
    if not _is_num(cliff) or cliff > cfg.perturbation_cliff_max:
        return _r(name, CE, threshold=cfg.perturbation_cliff_max,
                  detail=f"sweep cliff threshold {cliff} is looser than the owner's")  # fmt: skip
    fragile = s.get("fragile")
    # Only a real bool counts (test-writer finding: 0 or "" read as not fragile).
    status = PASS if fragile is False else FAIL if fragile is True else CE
    return _r(name, status, fragile, False, cliff_threshold=cliff,
              cliff_params=s.get("cliff_params"), worst_degradation=s.get("worst_degradation"),
              n_variants_run=s.get("n_variants_run"), n_errors=s.get("n_errors"),
              n_refused=s.get("n_refused"),
              detail="incomplete sweep or no positive baseline" if fragile is None else "",
              )  # fmt: skip


def gate_regimes(
    reg: RobustnessBody | None, governance: RegimeConfig | None, cfg: GateConfig
) -> GateResult:
    """Every owner-set stress period fully covered, with max drawdown within the
    Monte Carlo bound. The ledger run must have used the governance periods."""
    name = "regimes"
    if (miss := _rob_missing(name, reg, "regimes")) is not None:
        return miss
    assert reg is not None  # noqa: S101
    if governance is None:
        return _r(name, CE, detail="governance regime config unreadable")
    want = [p.model_dump(mode="json") for p in governance.periods]
    if reg.params.get("source") != "config/governance" or reg.params.get("periods") != want:
        return _r(name, CE, detail="regime run did not use the governance periods")
    slices = {s["name"]: s for s in reg.summary.get("slices", [])  # type: ignore[union-attr]
              if isinstance(s, dict) and s.get("kind") == "period"}  # fmt: skip
    dds: dict[str, JsonValue] = {}
    worse: list[str] = []
    for p in governance.periods:
        sl = slices.get(p.name)
        if sl is None or sl.get("coverage") != "full":
            cov = None if sl is None else sl.get("coverage")
            return _r(name, CE, threshold=cfg.mc_max_drawdown,
                      detail=f"period {p.name} coverage {cov}: cannot evaluate")  # fmt: skip
        dd = sl.get("max_drawdown")
        if not _is_num(dd):
            return _r(name, CE, detail=f"period {p.name}: no drawdown")
        dds[p.name] = float(dd)
        if dd > cfg.mc_max_drawdown:
            worse.append(p.name)
    return _r(name, FAIL if worse else PASS, dds, cfg.mc_max_drawdown,
              result_sha256=reg.result_sha256,
              detail=f"drawdown above bound in {worse}" if worse else "")  # fmt: skip


def gate_correlation(
    sessions: Sequence[date],
    returns: Sequence[float],
    promoted: Sequence[tuple[str, Sequence[date], Sequence[float]]],
    cfg: GateConfig,
) -> GateResult:
    """|rho| of per-session returns against each promoted strategy (common sessions)."""
    mine = dict(zip(sessions, returns, strict=True))
    rhos: dict[str, JsonValue] = {}
    worse: list[str] = []
    for sid, ss, rs in promoted:
        other = dict(zip(ss, rs, strict=True))
        common = sorted(set(mine) & set(other))
        if len(common) < cfg.corr_min_overlap:
            return _r("correlation", CE, threshold=cfg.corr_max_abs,
                      detail=f"{len(common)} sessions in common with {sid} "
                             f"< {cfg.corr_min_overlap}")  # fmt: skip
        c = corr([mine[d] for d in common], [other[d] for d in common])
        if c is None:
            return _r("correlation", CE, detail=f"no variance in common sessions with {sid}")
        rhos[sid] = c
        if abs(c) > cfg.corr_max_abs:
            worse.append(sid)
    return _r("correlation", FAIL if worse else PASS, rhos, cfg.corr_max_abs,
              n_promoted=len(promoted),
              detail=f"too correlated with {worse}" if worse else "")  # fmt: skip


# ------------------------------------------------------------------ holdout
def gate_holdout_trades(n_trades: int, cfg: GateConfig) -> GateResult:
    """Owner: fewer than ``holdout_min_trades`` is CANNOT_EVALUATE."""
    ok = n_trades >= cfg.holdout_min_trades
    return _r("holdout_trades", PASS if ok else CE, n_trades, cfg.holdout_min_trades,
              detail="" if ok else "too few holdout trades to judge")  # fmt: skip


def gate_holdout_cost(n_trades: int, net_pnl: Decimal, stress: int, cfg: GateConfig) -> GateResult:
    th = f"> 0 at {cfg.cost_stress}x"
    if n_trades == 0:
        return _r("holdout_cost_stress", CE, threshold=th, detail="no holdout trades")
    exp = net_pnl / n_trades
    return _r("holdout_cost_stress", PASS if net_pnl > 0 else FAIL, str(exp), th,
              net_pnl=str(net_pnl), n_trades=n_trades, stress=stress)  # fmt: skip


def gate_holdout_sharpe(
    holdout_returns: Sequence[float], in_sample_sharpe: float | None, cfg: GateConfig
) -> GateResult:
    """Holdout per-session Sharpe >= ratio x in-sample per-session Sharpe (1x)."""
    if in_sample_sharpe is None or in_sample_sharpe <= 0:
        return _r("holdout_sharpe", CE, detail="in-sample Sharpe n/a or not positive")
    need = cfg.holdout_sharpe_ratio_min * in_sample_sharpe
    hs = sharpe(holdout_returns) if len(holdout_returns) >= 2 else None
    if hs is None:
        return _r("holdout_sharpe", CE, threshold=need, detail="holdout Sharpe n/a")
    return _r("holdout_sharpe", PASS if hs >= need else FAIL, hs, need,
              in_sample_sharpe=in_sample_sharpe, ratio=cfg.holdout_sharpe_ratio_min)  # fmt: skip


def gate_holdout_drawdown(holdout_returns: Sequence[float], cfg: GateConfig) -> GateResult:
    if not holdout_returns:
        return _r("holdout_drawdown", CE, detail="no holdout sessions")
    dd = max_drawdown(holdout_returns)
    return _r("holdout_drawdown", PASS if dd <= cfg.mc_max_drawdown else FAIL, dd,
              cfg.mc_max_drawdown)  # fmt: skip
