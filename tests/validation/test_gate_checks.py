"""Phase 4D: each gate function on hand-built inputs (no engine, no ledger)."""

from __future__ import annotations

import math
import random
from datetime import date, time, timedelta
from decimal import Decimal
from typing import Any

import pytest
from tests.backtester.helpers import calendar
from tests.validation.conftest import TEST_GATES

from kestrel_validation import gate_checks as gc
from kestrel_validation.dsr import DsrAtCount, DsrReport
from kestrel_validation.gates import GateConfig, GateResult, Status
from kestrel_validation.regimes import RegimeConfig
from kestrel_validation.stats import max_drawdown, sharpe
from kestrel_validation.trials import RobustnessBody, TrialBody, TrialMetrics

CFG = GateConfig.model_validate(TEST_GATES)
H = "a" * 64
PASS, FAIL, CE = Status.PASS, Status.FAIL, Status.CANNOT_EVALUATE


def rob(test: str, summary: dict[str, Any], params: dict[str, Any] | None = None,
        status: str = "ok") -> RobustnessBody:  # fmt: skip
    return RobustnessBody.model_validate({
        "family_id": "fam", "strategy_id": "s", "spec_hash": H, "data_hash": "d",
        "cost_hash": "c", "run_hash": H, "test": test, "params": params or {},
        "status": status, "error": None if status == "ok" else "boom",
        "summary": summary if status == "ok" else {},
        "result_sha256": H if status == "ok" else None,
    })  # fmt: skip


# ------------------------------------------------------------- independent trades
def test_trades_in_one_bucket_on_one_session_count_once() -> None:
    d = date(2024, 1, 2)
    trades = [("QQQ", d), ("SPY", d)]
    buckets = {"QQQ": "eq", "SPY": "eq"}
    b, c, _ = gc.effective_trades(trades, buckets, {}, 20)
    assert b == 1
    assert c == pytest.approx(1.0)  # no common sessions: rho counts as 1


def test_correlation_n_catches_correlated_symbols_in_different_buckets() -> None:
    rng = random.Random(1)
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(100)]
    base = [rng.gauss(0, 0.01) for _ in days]
    rets = {"A": dict(zip(days, base, strict=True)),
            "B": {d: x + rng.gauss(0, 0.001) for d, x in zip(days, base, strict=True)}}  # fmt: skip
    trades = [(s, d) for d in days[:50] for s in ("A", "B")]
    b, c, rhos = gc.effective_trades(trades, {"A": "x", "B": "y"}, rets, 20)
    assert b == 100  # different buckets: the bucket rule alone sees 100
    assert c < 52  # nearly 1 per session
    assert rhos["A|B"] > 0.99
    g = gc.gate_independent_trades(trades, {"A": "x", "B": "y"}, rets, CFG)
    assert g.value == pytest.approx(c)  # the smaller one counts
    assert g.status is FAIL  # 51 < 60


def test_negative_correlation_is_floored_and_same_symbol_is_one() -> None:
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(40)]
    xs = [math.sin(i) for i in range(40)]
    rets = {"A": dict(zip(days, xs, strict=True)),
            "B": {d: -x for d, x in zip(days, xs, strict=True)}}  # fmt: skip
    _, c, rhos = gc.effective_trades([("A", days[0]), ("B", days[0])], {}, rets, 20)
    assert rhos["A|B"] == 0.0
    assert c == pytest.approx(2.0)
    _, c2, _ = gc.effective_trades([("A", days[0]), ("A", days[0])], {}, rets, 20)
    assert c2 == pytest.approx(1.0)


# ------------------------------------------------------------- years
def _year_world(per_year: dict[int, float]) -> tuple[list[date], list[float], Any]:
    days: list[date] = []
    for y in range(2017, 2026):
        days += [date(y, m, 10) for m in range(1, 13)]
    cal = calendar(days, close=time(10, 30))
    sessions = [d for d in days if 2018 <= d.year <= 2024]
    rets = [per_year.get(d.year, 0.0) / 12 for d in sessions]
    return sessions, rets, cal


def test_years_pass_when_spread_and_fail_when_one_year_carries() -> None:
    s, r, cal = _year_world(dict.fromkeys(range(2018, 2025), 0.02))
    g = gc.gate_years(s, r, cal, CFG)
    assert g.status is PASS
    assert g.inputs["n_full_years"] == 7
    one = {2018: -0.001, 2019: -0.001, 2020: 0.2, 2021: 0.001, 2022: -0.001, 2023: 0.0,
           2024: 0.001}  # fmt: skip
    s, r, cal = _year_world(one)
    g = gc.gate_years(s, r, cal, CFG)
    assert g.status is FAIL
    assert "best year share" in g.detail


def test_years_cannot_evaluate_below_the_minimum_and_skip_partial_years() -> None:
    days = [date(y, m, 10) for y in range(2019, 2024) for m in range(1, 13)]
    cal = calendar(days, close=time(10, 30))
    # The fixture calendar covers 2018-12-31..2023-12-20 (sessions +/- 10 days):
    # it cannot say whether Dec 21-31 2023 had sessions, so 2023 is not full.
    g = gc.gate_years(days, [0.001] * len(days), cal, CFG)
    assert g.status is CE
    assert g.value == 4
    assert "2023" not in g.inputs["by_year"]  # type: ignore[operator]


# ------------------------------------------------------------- Monte Carlo
def _boot(returns: list[float], p95: float = 0.05, paths: int = 200,
          blocks: tuple[int, ...] = (5, 10, 20)) -> RobustnessBody:  # fmt: skip
    obs = max_drawdown(returns)
    return rob("bootstrap", {"blocks": [
        {"block": b, "n_paths": paths, "max_drawdown": {"p95": p95}, "observed_max_drawdown": obs}
        for b in blocks]})  # fmt: skip


def test_monte_carlo_gate() -> None:
    rets = [0.01, -0.02, 0.015, -0.005] * 10
    assert gc.gate_monte_carlo(_boot(rets), rets, CFG).status is PASS
    assert gc.gate_monte_carlo(_boot(rets, p95=0.2), rets, CFG).status is FAIL
    assert gc.gate_monte_carlo(_boot(rets, paths=50), rets, CFG).status is CE
    assert gc.gate_monte_carlo(_boot(rets, blocks=(5, 10)), rets, CFG).status is CE
    other = [x * 2 for x in rets]  # bootstrap of another series
    assert gc.gate_monte_carlo(_boot(other), rets, CFG).status is CE
    assert gc.gate_monte_carlo(None, rets, CFG).status is CE
    assert gc.gate_monte_carlo(rob("bootstrap", {}, status="error"), rets, CFG).status is CE


# ------------------------------------------------------------- nulls
def _null(p: float = 0.04, done: int = 24, drop: float | None = 0.0, cs: float = 1.5) -> Any:
    return rob("null", {"p_value_sharpe": p, "n_completed": done, "drop_rate": drop,
                        "candidate_sharpe": cs, "n_unmatched": 0},
               {"seed": 1, "n_nulls": done})  # fmt: skip


def test_null_gates() -> None:
    assert gc.gate_nulls(_null(), 1.5, CFG).status is PASS
    # Owner: a drop rate over the limit means the p-value is not judged at all.
    assert gc.gate_nulls(_null(p=0.01, drop=0.2), 1.5, CFG).status is CE
    assert gc.gate_nulls(_null(p=0.9, drop=0.2), 1.5, CFG).status is CE
    assert gc.gate_nulls(_null(p=0.06), 1.5, CFG).status is FAIL
    assert gc.gate_nulls(_null(done=19), 1.5, CFG).status is CE
    assert gc.gate_nulls(_null(), 1.4, CFG).status is CE  # not this candidate's run


def test_null_drop_rate_above_limit_is_never_fail_or_pass() -> None:
    assert gc.gate_null_drop_rate(_null(drop=0.05), CFG).status is PASS
    for drop in (0.051, 0.5, None):
        assert gc.gate_null_drop_rate(_null(drop=drop), CFG).status is CE
    assert gc.gate_null_drop_rate(None, CFG).status is CE


# ------------------------------------------------------------- perturbation
def test_perturbation_gate() -> None:
    def p(fragile: bool | None, cliff: float = 0.5) -> RobustnessBody:
        return rob("perturbation", {"fragile": fragile, "cliff_params": []},
                   {"cliff_threshold": cliff})  # fmt: skip

    assert gc.gate_perturbation(p(False), CFG).status is PASS
    assert gc.gate_perturbation(p(True), CFG).status is FAIL
    assert gc.gate_perturbation(p(None), CFG).status is CE
    assert gc.gate_perturbation(p(False, cliff=0.9), CFG).status is CE  # looser sweep


# ------------------------------------------------------------- regimes
GOV = RegimeConfig.model_validate({"periods": [{"name": "r1", "start": "2020-03-01",
                                                "end": "2020-03-31"}],
                                   "approved_by": "t", "set_on": "2026-12-21"})  # fmt: skip


def _reg(coverage: str = "full", dd: float = 0.05, source: str = "config/governance") -> Any:
    return rob("regimes",
               {"slices": [{"name": "r1", "kind": "period", "coverage": coverage,
                            "max_drawdown": dd}]},
               {"source": source,
                "periods": [p.model_dump(mode="json") for p in GOV.periods]})  # fmt: skip


def test_regime_gate() -> None:
    assert gc.gate_regimes(_reg(), GOV, CFG).status is PASS
    assert gc.gate_regimes(_reg(dd=0.2), GOV, CFG).status is FAIL
    assert gc.gate_regimes(_reg(coverage="partial"), GOV, CFG).status is CE
    assert gc.gate_regimes(_reg(coverage="none"), GOV, CFG).status is CE
    assert gc.gate_regimes(_reg(source="caller"), GOV, CFG).status is CE
    assert gc.gate_regimes(_reg(), None, CFG).status is CE


# ------------------------------------------------------------- correlation
def test_correlation_gate() -> None:
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(60)]
    rng = random.Random(3)
    mine = [rng.gauss(0, 1) for _ in days]
    indep = [rng.gauss(0, 1) for _ in days]
    assert gc.gate_correlation(days, mine, [], CFG).status is PASS
    assert gc.gate_correlation(days, mine, [("x", days, indep)], CFG).status is PASS
    assert gc.gate_correlation(days, mine, [("x", days, mine)], CFG).status is FAIL
    neg = [-x for x in mine]
    assert gc.gate_correlation(days, mine, [("x", days, neg)], CFG).status is FAIL  # |rho|
    assert gc.gate_correlation(days, mine, [("x", days[:30], indep[:30])], CFG).status is CE


# ------------------------------------------------------------- cost, DSR, PBO, holdout
def _trial(net: str, n: int) -> TrialBody:
    return TrialBody.model_validate({
        "family_id": "fam", "strategy_id": "s", "spec_hash": H, "spec": {}, "run": {},
        "stress": 2, "git_sha": "g", "config_hash": "c", "cost_hash": "c", "data_hash": "d",
        "status": "ok", "metrics": TrialMetrics(n_sessions=10, n_trades=n, sharpe=0.1, skew=0,
                                                kurtosis=3, total_return=0.0,
                                                ending_equity=Decimal(100000) + Decimal(net),
                                                returns_sha256=H)})  # fmt: skip


def test_cost_gate() -> None:
    eq = Decimal(100000)
    assert gc.gate_cost(_trial("10", 5), eq, CFG).status is PASS
    assert gc.gate_cost(_trial("-10", 5), eq, CFG).status is FAIL
    assert gc.gate_cost(_trial("0", 5), eq, CFG).status is FAIL
    assert gc.gate_cost(_trial("0", 0), eq, CFG).status is CE
    assert gc.gate_cost(None, eq, CFG).status is CE


def test_dsr_gate_uses_the_lower_dsr() -> None:
    def at(n: int, d: float) -> DsrAtCount:
        return DsrAtCount(n_trials=n, sr_variance=0.01, sr_benchmark=0.1, dsr=d)

    rep = DsrReport(sharpe=0.3, n_obs=500, skew=0.0, kurtosis=3.0, family=at(5, 0.99),
                    global_=at(50, 0.90))  # fmt: skip
    g = gc.gate_dsr(rep, CFG)
    assert g.status is FAIL
    assert g.value == 0.90


def test_pbo_with_one_variant_cannot_evaluate() -> None:
    assert gc.gate_pbo({"a": [0.0] * 40}, CFG).status is CE


def test_holdout_gates() -> None:
    assert gc.gate_holdout_trades(29, CFG).status is CE  # owner: < 30 = cannot evaluate
    assert gc.gate_holdout_trades(30, CFG).status is PASS
    assert gc.gate_holdout_cost(0, Decimal(5), 2, CFG).status is CE
    assert gc.gate_holdout_cost(3, Decimal(-5), 2, CFG).status is FAIL
    rets = [0.01, 0.0, 0.02, -0.005] * 10
    hs = sharpe(rets)
    assert hs is not None
    assert gc.gate_holdout_sharpe(rets, hs / 0.25, CFG).status is PASS  # exactly the ratio
    assert gc.gate_holdout_sharpe(rets, hs / 0.24, CFG).status is FAIL
    assert gc.gate_holdout_sharpe(rets, None, CFG).status is CE
    assert gc.gate_holdout_drawdown([-0.2], CFG).status is FAIL
    assert gc.gate_holdout_drawdown([], CFG).status is CE


def test_a_gate_that_raises_cannot_evaluate() -> None:
    def boom() -> GateResult:
        raise ZeroDivisionError("bug")

    g = gc.guarded("dsr", boom)
    assert g.status is CE
    assert "ZeroDivisionError" in g.detail


def test_non_finite_values_are_stored_as_none() -> None:
    g = gc.gate_holdout_drawdown([math.inf], CFG)
    assert g.value is None or math.isfinite(g.value)  # type: ignore[arg-type]
