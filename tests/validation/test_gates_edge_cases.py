"""Phase 4D: edge cases of the promotion gates (boundaries, malformed evidence,
ledger tampering, status derivation, PAPER_AUTO approvals, the null sampler).

No engine and no lake: hand-built inputs, crafted gate records and a fake engine
for the null sampler. Tests written by the test-writer pass; the gaps they found
(bools read as numbers, a negative drop rate, a non-bool ``fragile``, duplicate
bootstrap rows, ``true`` as a config count, an unaudited unknown approval id) were
fixed in the same phase.
"""

from __future__ import annotations

import itertools
import json
import math
import random
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.backtester.helpers import calendar
from tests.core.conftest import registry_config
from tests.validation.conftest import TEST_GATES
from tests.validation.helpers import registry

from kestrel_core.approvals import ApprovalQueue, Principal, PrincipalKind
from kestrel_core.clock import FakeClock
from kestrel_core.errors import ApprovalError
from kestrel_core.registry import Registry
from kestrel_validation import gate_checks as gc
from kestrel_validation import gates, promotion
from kestrel_validation.gates import (
    GENESIS,
    HOLDOUT_GATES,
    IN_SAMPLE_GATES,
    EvaluationBody,
    GateConfig,
    GateEntry,
    GateIntegrityError,
    GateRefusedError,
    GateResult,
    HoldoutResult,
    JsonlGateLedger,
    PaperAutoBody,
    RevocationBody,
    Status,
    _governance_gate_store,
    _status_of,
    combine,
    gate_status,
    holdout_status,
)
from kestrel_validation.null import BarKey, _one_null
from kestrel_validation.stats import max_drawdown
from kestrel_validation.trials import RobustnessBody

CFG = GateConfig.model_validate(TEST_GATES)
H = "a" * 64
SPEC = "b" * 64
RUN = "9" * 64  # run-config hash (fixture)
P, F, CE = Status.PASS, Status.FAIL, Status.CANNOT_EVALUATE
OWNER = Principal(id="owner", kind=PrincipalKind.HUMAN)


def rob(test: str, summary: dict[str, Any], params: dict[str, Any] | None = None) -> RobustnessBody:
    return RobustnessBody.model_validate({
        "family_id": "fam", "strategy_id": "s", "spec_hash": H, "data_hash": "d",
        "cost_hash": "c", "run_hash": H, "test": test, "params": params or {},
        "status": "ok", "error": None, "summary": summary, "result_sha256": H,
    })  # fmt: skip


# ===================================================================== years
def _years_world(
    first: int, last: int, per_year: dict[int, float]
) -> tuple[list[date], list[float], Any]:
    """One session per month (the 10th). The calendar spans a year either side so
    every year in [first, last] is full. Each year's P&L sits on its first session
    (exact sums, no float drift from splitting)."""
    days = [date(y, m, 10) for y in range(first - 1, last + 2) for m in range(1, 13)]
    cal = calendar(days, close=time(10, 30))
    sessions = [d for d in days if first <= d.year <= last]
    rets = [per_year.get(d.year, 0.0) if d.month == 1 else 0.0 for d in sessions]
    return sessions, rets, cal


def test_years_exactly_the_minimum_full_years_is_evaluated() -> None:
    ys = dict.fromkeys(range(2018, 2023), 0.0625)  # 5 years
    s, r, cal = _years_world(2018, 2022, ys)
    g = gc.gate_years(s, r, cal, CFG)
    assert g.inputs["n_full_years"] == 5
    assert g.status is P
    s, r, cal = _years_world(2018, 2021, ys)  # 4 years: below the owner's 5
    assert gc.gate_years(s, r, cal, CFG).status is CE


def test_best_year_share_exactly_at_the_limit_passes_and_just_above_fails() -> None:
    # 0.5 / (0.5 + 4 * 0.1875) = 0.5 / 1.25 = 0.4 exactly (binary-exact inputs).
    at = {2018: 0.5, 2019: 0.1875, 2020: 0.1875, 2021: 0.1875, 2022: 0.1875}
    s, r, cal = _years_world(2018, 2022, at)
    g = gc.gate_years(s, r, cal, CFG)
    assert isinstance(g.value, dict)
    assert g.value["best_share"] == 0.4
    assert g.status is P
    above = {**at, 2019: 0.125}  # 0.5 / 1.0625 > 0.4
    s, r, cal = _years_world(2018, 2022, above)
    g = gc.gate_years(s, r, cal, CFG)
    assert g.status is F
    assert "best year share" in g.detail


def test_positive_year_share_exactly_at_the_limit() -> None:
    # 10 full years, 7 positive: 7/10 == 0.7 is not below the owner's 0.70.
    ys = {y: (0.125 if i < 7 else -0.0078125) for i, y in enumerate(range(2014, 2024))}
    s, r, cal = _years_world(2014, 2023, ys)
    assert gc.gate_years(s, r, cal, CFG).status is P
    ys[2020] = -0.0078125  # 6 positive of 10
    s, r, cal = _years_world(2014, 2023, ys)
    g = gc.gate_years(s, r, cal, CFG)
    assert g.status is F
    assert "positive years" in g.detail


@pytest.mark.parametrize(
    "per_year",
    [
        {2018: 0.25, 2019: -0.25, 2020: 0.0625, 2021: -0.0625, 2022: 0.0},  # net exactly 0
        dict.fromkeys(range(2018, 2023), -0.01),  # every year loses
        dict.fromkeys(range(2018, 2023), 0.0),  # never traded
    ],
)
def test_years_net_not_positive_fails(per_year: dict[int, float]) -> None:
    s, r, cal = _years_world(2018, 2022, per_year)
    g = gc.gate_years(s, r, cal, CFG)
    assert g.status is F
    assert isinstance(g.value, dict)
    assert g.value["best_share"] is None


def test_years_misaligned_or_empty_series_cannot_evaluate_via_guarded() -> None:
    s, r, cal = _years_world(2018, 2022, dict.fromkeys(range(2018, 2023), 0.0625))
    g = gc.guarded("years", lambda: gc.gate_years(s, r[:-1], cal, CFG))
    assert g.status is CE
    assert "ValueError" in g.detail
    g = gc.guarded("years", lambda: gc.gate_years([], [], cal, CFG))
    assert g.status is CE


# ===================================================================== independent trades
def _orthogonal(days: list[date]) -> dict[str, dict[date, float]]:
    """A and B with correlation exactly 0 over ``days`` (len divisible by 4)."""
    a = [1.0, -1.0, 1.0, -1.0] * (len(days) // 4)
    b = [1.0, 1.0, -1.0, -1.0] * (len(days) // 4)
    return {"A": dict(zip(days, a, strict=True)), "B": dict(zip(days, b, strict=True))}


DAYS40 = [date(2024, 1, 1) + timedelta(days=i) for i in range(40)]


def test_three_symbols_mixed_buckets_on_one_session() -> None:
    d = DAYS40[0]
    trades = [("A", d), ("B", d), ("C", d)]
    buckets = {"A": "eq", "B": "eq"}  # C has no bucket: its own
    rets = _orthogonal(DAYS40)  # C is missing from the returns map
    b, c, rhos = gc.effective_trades(trades, buckets, rets, 20)
    assert b == 2
    assert rhos["A|B"] == pytest.approx(0.0, abs=1e-12)
    assert rhos["A|C"] == 1.0  # missing symbol: conservative rho 1
    assert rhos["B|C"] == 1.0
    # rbar = (0 + 1 + 1) / 3; n_eff = 3 / (1 + 2 * 2/3) = 9/7
    assert c == pytest.approx(9 / 7)
    g = gc.gate_independent_trades(trades, buckets, rets, CFG)
    assert g.value == pytest.approx(9 / 7)  # the smaller of 2 and 9/7


def test_same_symbol_twice_on_a_session_counts_less_than_two() -> None:
    d = DAYS40[0]
    b, c, _ = gc.effective_trades([("A", d), ("A", d), ("B", d)], {}, _orthogonal(DAYS40), 20)
    assert b == 2
    assert c == pytest.approx(3 / (1 + 2 * (1 / 3)))  # pairs: A-A 1, A-B 0, A-B 0


def test_min_corr_sessions_boundary() -> None:
    rets = _orthogonal(DAYS40[:20])
    trades = [("A", DAYS40[0]), ("B", DAYS40[0])]
    _, c, _ = gc.effective_trades(trades, {}, rets, 20)  # exactly 20 common: measured
    assert c == pytest.approx(2.0)
    _, c, rhos = gc.effective_trades(trades, {}, rets, 21)  # too few: rho 1
    assert rhos["A|B"] == 1.0
    assert c == pytest.approx(1.0)


def test_independent_trades_exactly_at_the_minimum() -> None:
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(CFG.min_independent_trades)]
    trades = [("A", d) for d in days]
    assert gc.gate_independent_trades(trades, {}, {}, CFG).status is P
    assert gc.gate_independent_trades(trades[:-1], {}, {}, CFG).status is F
    assert gc.gate_independent_trades([], {}, {}, CFG).status is F


# ===================================================================== Monte Carlo
RETS = [0.01, -0.02, 0.015, -0.005] * 10


def _boot_rows(p95: Any = 0.05, paths: Any = 300, obs: Any = None,
               blocks: tuple[int, ...] = (5, 10, 20)) -> list[dict[str, Any]]:  # fmt: skip
    o = max_drawdown(RETS) if obs is None else obs
    return [{"block": b, "n_paths": paths, "max_drawdown": {"p95": p95},
             "observed_max_drawdown": o} for b in blocks]  # fmt: skip


@pytest.mark.parametrize(
    "rows",
    [
        _boot_rows(p95=None),
        _boot_rows(p95="0.05"),
        _boot_rows(paths=None),
        _boot_rows(paths="5000"),
        _boot_rows(paths=300.0),  # a float path count is not trusted
        _boot_rows(paths=True),
        [
            *_boot_rows(obs=None),
            {
                "block": 5,
                "n_paths": 300,
                "max_drawdown": None,
                "observed_max_drawdown": max_drawdown(RETS),
            },
        ],
        _boot_rows(obs="x"),
        [
            {
                "block": str(b),
                "n_paths": 300,
                "max_drawdown": {"p95": 0.05},
                "observed_max_drawdown": max_drawdown(RETS),
            }
            for b in (5, 10, 20)
        ],
        ["not a row", 5, None],
    ],
)
def test_monte_carlo_malformed_rows_cannot_evaluate(rows: list[Any]) -> None:
    assert gc.gate_monte_carlo(rob("bootstrap", {"blocks": rows}), RETS, CFG).status is CE


@pytest.mark.parametrize("blocks", [None, 5, {"block": 5}])
def test_monte_carlo_blocks_not_a_list_fails_closed(blocks: Any) -> None:
    boot = rob("bootstrap", {"blocks": blocks})
    g = gc.guarded("monte_carlo_drawdown", lambda: gc.gate_monte_carlo(boot, RETS, CFG))
    assert g.status is CE


def test_monte_carlo_extra_block_sizes_and_boundary() -> None:
    rows = _boot_rows(blocks=(2, 5, 10, 20, 40))
    rows[0]["max_drawdown"] = {"p95": 0.99}  # block 2 is not an owner block: ignored
    g = gc.gate_monte_carlo(rob("bootstrap", {"blocks": rows}), RETS, CFG)
    assert g.status is P
    assert isinstance(g.inputs["p95_by_block"], dict)
    assert set(g.inputs["p95_by_block"]) == {"5", "10", "20"}
    at = _boot_rows(p95=CFG.mc_max_drawdown)
    assert gc.gate_monte_carlo(rob("bootstrap", {"blocks": at}), RETS, CFG).status is P
    one_bad = _boot_rows()
    one_bad[2]["max_drawdown"] = {"p95": 0.1501}  # worst block decides
    assert gc.gate_monte_carlo(rob("bootstrap", {"blocks": one_bad}), RETS, CFG).status is F


def test_monte_carlo_duplicate_block_rows_are_ambiguous() -> None:
    rows = _boot_rows()
    rows.insert(0, {**rows[0], "max_drawdown": {"p95": 0.9}})  # a failing row for block 5
    assert gc.gate_monte_carlo(rob("bootstrap", {"blocks": rows}), RETS, CFG).status is not P


# ===================================================================== nulls
def _null(**over: Any) -> RobustnessBody:
    s = {"p_value_sharpe": 0.04, "n_completed": 20, "drop_rate": 0.0,
         "candidate_sharpe": 1.5, "n_unmatched": 0, **over}  # fmt: skip
    return rob("null", s, {"seed": 1, "n_nulls": 20})


def test_null_boundaries() -> None:
    g = gc.gate_nulls(_null(p_value_sharpe=CFG.null_p_max), 1.5, CFG)
    assert g.status is P  # p == threshold: p <= p_max
    assert gc.gate_nulls(_null(n_completed=CFG.null_min_n), 1.5, CFG).status is P
    assert gc.gate_nulls(_null(n_completed=CFG.null_min_n - 1), 1.5, CFG).status is CE


@pytest.mark.parametrize(
    "over",
    [
        {"n_completed": True},  # bool is an int in Python: True == 1 < 20
        {"n_completed": 20.0},
        {"n_completed": "200"},
        {"n_completed": None},
        {"p_value_sharpe": None},
        {"p_value_sharpe": "0.01"},
        {"candidate_sharpe": None},
    ],
)
def test_null_malformed_summary_cannot_evaluate(over: dict[str, Any]) -> None:
    assert gc.gate_nulls(_null(**over), 1.5, CFG).status is CE


def test_null_candidate_sharpe_nan_cannot_evaluate() -> None:
    """promotion passes NaN when the trial has no Sharpe; NaN never matches."""
    assert gc.gate_nulls(_null(), math.nan, CFG).status is CE


@pytest.mark.parametrize("rate", ["0.0", True, None])
def test_null_drop_rate_malformed_cannot_evaluate(rate: Any) -> None:
    # True == 1 > the limit, so CE (by luck, not by type check).
    assert gc.gate_null_drop_rate(_null(drop_rate=rate), CFG).status is CE


@pytest.mark.parametrize("bad", [math.inf, -math.inf, math.nan])
def test_robustness_evidence_with_non_finite_values_is_refused_upstream(bad: float) -> None:
    with pytest.raises(ValueError, match="inf or NaN"):
        _null(drop_rate=bad)


# Bool-as-number slips through isinstance(x, float | int) checks. A summary value
# False is treated as 0.0 (best possible p-value / drop rate / drawdown).
def test_null_p_value_false_is_not_a_pass() -> None:
    assert gc.gate_nulls(_null(p_value_sharpe=False), 1.5, CFG).status is not P


def test_null_drop_rate_false_is_not_a_pass() -> None:
    assert gc.gate_null_drop_rate(_null(drop_rate=False), CFG).status is not P


def test_negative_null_drop_rate_is_not_a_pass() -> None:
    assert gc.gate_null_drop_rate(_null(drop_rate=-0.1), CFG).status is not P


def test_monte_carlo_false_drawdowns_are_not_a_pass() -> None:
    up = [0.01] * 40  # never draws down: observed 0.0 == False
    rows = [{"block": b, "n_paths": 300, "max_drawdown": {"p95": False},
             "observed_max_drawdown": False} for b in (5, 10, 20)]  # fmt: skip
    assert gc.gate_monte_carlo(rob("bootstrap", {"blocks": rows}), up, CFG).status is not P


@pytest.mark.parametrize("fragile", [0, "", []])
def test_perturbation_non_bool_fragile_is_not_a_pass(fragile: Any) -> None:
    pert = rob("perturbation", {"fragile": fragile}, {"cliff_threshold": 0.5})
    assert gc.gate_perturbation(pert, CFG).status is not P


def test_perturbation_cliff_bool_and_boundary() -> None:
    def p(cliff: Any) -> RobustnessBody:
        return rob("perturbation", {"fragile": False}, {"cliff_threshold": cliff})

    assert gc.gate_perturbation(p(CFG.perturbation_cliff_max), CFG).status is P  # equal
    assert gc.gate_perturbation(p(True), CFG).status is CE  # True == 1 > 0.5
    assert gc.gate_perturbation(p(None), CFG).status is CE
    assert gc.gate_perturbation(p("0.1"), CFG).status is CE


# ===================================================================== correlation
def test_correlation_with_a_zero_variance_promoted_series_cannot_evaluate() -> None:
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(60)]
    rng = random.Random(11)
    mine = [rng.gauss(0, 1) for _ in days]
    g = gc.gate_correlation(days, mine, [("flat", days, [0.0] * 60)], CFG)
    assert g.status is CE
    assert "no variance" in g.detail
    g = gc.gate_correlation(days, [0.001] * 60, [("x", days, mine)], CFG)  # candidate flat
    assert g.status is CE


def test_correlation_overlap_boundary_and_misaligned_promoted() -> None:
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(60)]
    rng = random.Random(12)
    mine = [rng.gauss(0, 1) for _ in days]
    other = [rng.gauss(0, 1) for _ in days]
    n = CFG.corr_min_overlap
    assert gc.gate_correlation(days, mine, [("x", days[:n], other[:n])], CFG).status is not CE
    assert gc.gate_correlation(days, mine, [("x", days[:n - 1], other[:n - 1])],
                               CFG).status is CE  # fmt: skip
    short = [("x", days, other[:-1])]
    g = gc.guarded("correlation", lambda: gc.gate_correlation(days, mine, short, CFG))
    assert g.status is CE
    # One bad promoted series is enough: no partial PASS.
    g = gc.gate_correlation(days, mine, [("ok", days, other), ("dup", days, mine)], CFG)
    assert g.status is F


# ===================================================================== holdout gates
def test_holdout_gate_edges() -> None:
    rets = [0.01, 0.0, 0.02, -0.005] * 10
    assert gc.gate_holdout_sharpe(rets, 0.0, CFG).status is CE
    assert gc.gate_holdout_sharpe(rets, -0.5, CFG).status is CE
    assert gc.gate_holdout_sharpe([0.01], 0.1, CFG).status is CE  # one session
    assert gc.gate_holdout_sharpe([0.01] * 40, 0.1, CFG).status is CE  # no variance
    assert gc.gate_holdout_cost(5, Decimal(0), 2, CFG).status is F  # net exactly 0
    assert gc.gate_holdout_drawdown([0.0] * 10, CFG).status is P
    # 1 - (1 - 0.15) is 0.15000000000000002 in floats: a nominal 15% fall fails
    # (conservative rounding direction).
    assert gc.gate_holdout_drawdown([-0.14], CFG).status is P
    assert gc.gate_holdout_drawdown([-CFG.mc_max_drawdown], CFG).status is F


# ===================================================================== GateConfig
@pytest.mark.parametrize("key", ["min_independent_trades", "null_min_n", "holdout_min_trades",
                                 "min_full_years"])  # fmt: skip
def test_config_rejects_bool_for_counts(key: str) -> None:
    with pytest.raises(ValueError, match="integer"):
        GateConfig.model_validate_json(json.dumps({**TEST_GATES, key: True}))


def test_config_rejects_bad_block_sizes() -> None:
    for blocks in ([], [5, 5], [0, 5], [-1]):
        with pytest.raises(ValueError, match=r"mc_block_sizes|at least 1"):
            GateConfig.model_validate({**TEST_GATES, "mc_block_sizes": blocks})


# ===================================================================== EvaluationBody
FULL_IN = tuple(GateResult(name=n, status=P) for n in sorted(IN_SAMPLE_GATES))


def _ev(  # noqa: PLR0913 - test builder, keyword-only
    *, sid: str = "s1", spec: str = SPEC, ins: tuple[GateResult, ...] | None = None,
        in_status: Status | None = None, holdout: HoldoutResult | None = None,
        status: Status | None = None, sessions: tuple[date, ...] = (),
        returns: tuple[float, ...] = ()) -> EvaluationBody:  # fmt: skip
    ins = FULL_IN if ins is None else ins
    in_status = combine([g.status for g in ins]) if in_status is None else in_status
    if status is None:
        status = in_status if in_status is not P else (holdout.status if holdout else CE)
    return EvaluationBody(
        strategy_id=sid, family_id="fam", spec_hash=spec, candidate_hash="c" * 64,
        trial_seq=1, trial_hash="d" * 64, data_hash="d", cost_hash="c", run_hash="e" * 64,
        run_config_hash=RUN,
        trial_git_sha="t", evaluator_git_sha="t", registry_head="0" * 64,
        in_sample=ins, in_sample_status=in_status, holdout=holdout, status=status,
        sessions=sessions, returns=returns,
    )  # fmt: skip


def _hold(status: Status, *gate_statuses: Status) -> HoldoutResult:
    gs = tuple(GateResult(name=f"holdout_g{i}", status=s) for i, s in enumerate(gate_statuses))
    return HoldoutResult(status=status, gates=gs)


def _hold_named(**statuses: Status) -> HoldoutResult:
    gs = tuple(GateResult(name=n, status=s) for n, s in statuses.items())
    return HoldoutResult(status=holdout_status(gs), gates=gs)


HOLD_PASS = _hold_named(**dict.fromkeys(sorted(HOLDOUT_GATES), P))


def test_holdout_cannot_evaluate_with_no_gates_is_valid_and_not_a_pass() -> None:
    ev = _ev(holdout=_hold(CE))
    assert ev.status is CE
    assert not ev.harness_passed


def test_holdout_pass_with_no_gates_is_rejected() -> None:
    with pytest.raises(ValueError, match="holdout PASS needs its gates"):
        _ev(holdout=_hold(P))


def test_a_pass_missing_any_single_gate_is_rejected() -> None:
    assert _ev(holdout=HOLD_PASS).harness_passed
    for drop in sorted(IN_SAMPLE_GATES):
        ins = tuple(g for g in FULL_IN if g.name != drop)
        with pytest.raises(ValueError, match="every in-sample and holdout gate"):
            _ev(ins=ins, holdout=HOLD_PASS)
    for drop in sorted(HOLDOUT_GATES):
        h = _hold_named(**{n: P for n in HOLDOUT_GATES if n != drop})
        with pytest.raises(ValueError, match="every in-sample and holdout gate"):
            _ev(holdout=h)
    extra = (*FULL_IN, GateResult(name="made_up_gate", status=P))
    with pytest.raises(ValueError, match="every in-sample and holdout gate"):
        _ev(ins=extra, holdout=HOLD_PASS)


def test_too_few_holdout_trades_is_cannot_evaluate_even_if_another_gate_fails() -> None:
    """Owner: < holdout_min_trades = CANNOT_EVALUATE, whatever the others say."""
    h = _hold_named(holdout_trades=CE, holdout_cost_stress=F, holdout_sharpe=F,
                    holdout_drawdown=P)  # fmt: skip
    assert h.status is CE
    assert _ev(holdout=h).status is CE
    forged = HoldoutResult(status=F, gates=h.gates)  # the plain combine() answer
    with pytest.raises(ValueError, match="holdout status"):
        _ev(holdout=forged)


def test_empty_in_sample_is_cannot_evaluate_only() -> None:
    assert _ev(ins=()).status is CE
    with pytest.raises(ValueError, match="in_sample_status"):
        _ev(ins=(), in_status=P, holdout=_hold(P, P), status=P)


@pytest.mark.parametrize(
    ("in_status", "holdout", "status"),
    [
        (F, None, CE),
        (CE, None, F),
        (CE, None, P),
        (P, "fail", P),
        (P, "ce", P),
        (P, None, P),
    ],
)
def test_tampered_status_combinations_are_rejected(
    in_status: Status, holdout: str | None, status: Status
) -> None:
    ins = (GateResult(name="dsr", status=in_status),)
    h = {"fail": _hold(F, F), "ce": _hold(CE, P, CE), None: None}[holdout]
    with pytest.raises(ValueError, match=r"status|holdout"):
        _ev(ins=ins, holdout=h, status=status)


def test_holdout_status_must_follow_its_gates() -> None:
    with pytest.raises(ValueError, match="holdout status"):
        _ev(holdout=_hold(P, P, F))
    with pytest.raises(ValueError, match="holdout status"):
        _ev(holdout=_hold(P, CE))
    assert _ev(holdout=HOLD_PASS).harness_passed


@pytest.mark.parametrize("bad", [math.inf, -math.inf, math.nan])
def test_non_finite_anywhere_is_rejected(bad: float) -> None:
    d = (date(2024, 1, 2), date(2024, 1, 3))
    with pytest.raises(ValueError, match="inf or NaN"):
        _ev(sessions=d, returns=(0.01, bad))
    nested = GateResult(name="dsr", status=P, inputs={"x": {"y": [1.0, bad]}})
    with pytest.raises(ValueError, match="inf or NaN"):
        _ev(ins=(nested,), holdout=HOLD_PASS)
    hg = HoldoutResult(status=P, gates=(GateResult(name="holdout_sharpe", status=P, value=bad),))
    with pytest.raises(ValueError, match="holdout result"):
        _ev(holdout=hg)


def test_sessions_and_returns_must_align() -> None:
    with pytest.raises(ValueError, match="differ in length"):
        _ev(sessions=(date(2024, 1, 2),), returns=())


# ===================================================================== gate ledger
def _path() -> Path:
    return gates.GATES_DIR / "gates.jsonl"


def _two_entries() -> list[str]:
    store = _governance_gate_store()
    store.append(actor="gov", kind="evaluation", body=_ev(sid="s1", holdout=HOLD_PASS))
    store.append(actor="gov", kind="evaluation", body=_ev(sid="s2", holdout=HOLD_PASS))
    return _path().read_text().splitlines()


def test_reordered_lines_fail_closed() -> None:
    a, b = _two_entries()
    _path().write_text(f"{b}\n{a}\n")
    with pytest.raises(GateIntegrityError, match="sequence gap"):
        gate_status("s1")


def test_duplicated_line_fails_closed() -> None:
    a, b = _two_entries()
    _path().write_text(f"{a}\n{b}\n{b}\n")
    with pytest.raises(GateIntegrityError):
        gate_status("s1")


def test_truncated_last_line_without_newline_fails_closed() -> None:
    a, b = _two_entries()
    _path().write_text(f"{a}\n{b[: len(b) // 2]}")
    with pytest.raises(GateIntegrityError, match="mid-line"):
        gate_status("s1")
    _path().write_text(f"{a}\n{b}")  # complete JSON but no final newline: still refused
    with pytest.raises(GateIntegrityError, match="mid-line"):
        gate_status("s1")


def test_blank_line_inside_the_ledger_fails_closed() -> None:
    a, b = _two_entries()
    _path().write_text(f"{a}\n\n{b}\n")
    with pytest.raises(GateIntegrityError, match="unreadable"):
        gate_status("s1")


def test_deleted_ledger_is_caught_by_the_audit_anchor() -> None:
    _two_entries()
    _path().unlink()  # JsonlGateLedger recreates an empty file
    with pytest.raises(GateIntegrityError, match="anchor"):
        gate_status("s1")


def test_empty_ledger_file_reads_as_no_entries(tmp_path: Path) -> None:
    p = tmp_path / "fresh" / "gates.jsonl"
    p.parent.mkdir()
    p.write_text("")
    led = JsonlGateLedger(p)
    assert led.entries() == []
    assert gate_status("anything") is None  # governance store, never written


def test_append_onto_a_tampered_ledger_refuses_and_writes_nothing() -> None:
    a, b = _two_entries()
    rec = json.loads(b)
    rec["actor"] = "someone-else"
    bad = f"{a}\n{json.dumps(rec)}\n"
    _path().write_text(bad)
    rev = RevocationBody(strategy_id="s1", reason="x")
    with pytest.raises(GateIntegrityError):
        _governance_gate_store().append(actor="gov", kind="revocation", body=rev)
    assert _path().read_text() == bad


def test_recomputed_hash_does_not_hide_an_inconsistent_body() -> None:
    """Forge a FAIL into a PASS and recompute the entry hash: the body schema
    (status must follow from the gates) still refuses it."""
    _two_entries()
    lines = _path().read_text().splitlines()
    rec = json.loads(lines[0])
    rec["body"]["in_sample"][0]["status"] = "FAIL"  # gates say FAIL, status still PASS
    e = GateEntry.model_validate(rec)
    forged = e.model_copy(update={"hash": e.compute_hash()})
    _path().write_text(forged.model_dump_json() + "\n")
    (gates.GATES_DIR / "audit.jsonl").unlink()  # even with no anchor to compare
    with pytest.raises(GateIntegrityError, match="schema"):
        gate_status("s1")


def test_a_refused_append_does_not_move_the_anchor() -> None:
    _two_entries()
    with pytest.raises(GateRefusedError):
        promotion.revoke_gate(actor="ops", strategy_id="never-evaluated", reason="x")
    promotion.revoke_gate(actor="ops", strategy_id="s1", reason="x")  # chain still verifies
    st = gate_status("s1")
    assert st is not None
    assert st.revoked


# ===================================================================== _status_of
def _store_eval(store: Any, sid: str, spec: str = SPEC, status: Status = P) -> GateEntry:
    if status is P:
        body = _ev(sid=sid, spec=spec, holdout=HOLD_PASS)
    else:
        body = _ev(sid=sid, spec=spec, ins=(GateResult(name="dsr", status=status),))
    e: GateEntry = store.append(actor="gov", kind="evaluation", body=body)
    return e


def _store_paper(store: Any, ev: GateEntry, sid: str = "s1", spec: str = SPEC) -> GateEntry:
    body = PaperAutoBody(
        strategy_id=sid, spec_hash=spec, run_config_hash=RUN,
        evaluation_seq=ev.seq, evaluation_hash=ev.hash,
        approval_id="fixture", approved_by="owner",
    )  # fmt: skip
    e: GateEntry = store.append(actor="gov", kind="paper_auto_enabled", body=body)
    return e


def test_paper_auto_pointing_at_an_older_evaluation_does_not_count() -> None:
    store = _governance_gate_store()
    old = _store_eval(store, "s1")
    _store_eval(store, "s1")  # same spec, newer evaluation
    _store_paper(store, old)
    st = store.status("s1")
    assert st is not None
    assert st.harness_passed
    assert not st.paper_auto_enabled


def test_paper_auto_with_a_different_spec_hash_does_not_count() -> None:
    store = _governance_gate_store()
    ev = _store_eval(store, "s1")
    _store_paper(store, ev, spec="f" * 64)
    st = store.status("s1")
    assert st is not None
    assert not st.paper_auto_enabled


def test_paper_auto_naming_another_strategys_evaluation_does_not_count() -> None:
    store = _governance_gate_store()
    _store_eval(store, "s1")
    other = _store_eval(store, "s2")
    _store_paper(store, other, sid="s1")
    st = store.status("s1")
    assert st is not None
    assert not st.paper_auto_enabled


def test_revocation_before_any_evaluation_is_ignored() -> None:
    store = _governance_gate_store()  # bypass revoke_gate's check: a raw entry
    store.append(actor="gov", kind="revocation", body=RevocationBody(strategy_id="s1", reason="x"))
    assert store.status("s1") is None
    _store_eval(store, "s1")
    st = store.status("s1")
    assert st is not None
    assert st.harness_passed
    assert not st.revoked


def test_paper_auto_after_a_revocation_does_not_count() -> None:
    store = _governance_gate_store()
    ev = _store_eval(store, "s1")
    store.append(actor="gov", kind="revocation", body=RevocationBody(strategy_id="s1", reason="x"))
    _store_paper(store, ev)
    st = store.status("s1")
    assert st is not None
    assert not st.harness_passed
    assert not st.paper_auto_enabled
    assert st.shadow_start is None


def test_interleaved_strategies_do_not_leak_into_each_other() -> None:
    store = _governance_gate_store()
    e1 = _store_eval(store, "s1")
    _store_eval(store, "s2")
    _store_paper(store, e1)
    store.append(actor="gov", kind="revocation", body=RevocationBody(strategy_id="s2", reason="x"))
    _store_eval(store, "s3", status=F)
    s1, s2, s3 = (store.status(s) for s in ("s1", "s2", "s3"))
    assert s1 is not None
    assert s1.harness_passed
    assert s1.paper_auto_enabled
    assert not s1.revoked
    assert s2 is not None
    assert s2.revoked
    assert not s2.harness_passed
    assert s3 is not None
    assert not s3.harness_passed
    assert s3.status is F
    assert [ev.strategy_id for _, ev in store.promoted()] == ["s1"]


def test_re_evaluation_after_revocation_clears_the_revoked_flag() -> None:
    store = _governance_gate_store()
    _store_eval(store, "s1")
    store.append(actor="gov", kind="revocation", body=RevocationBody(strategy_id="s1", reason="x"))
    _store_eval(store, "s1")
    st = store.status("s1")
    assert st is not None
    assert not st.revoked
    assert st.harness_passed
    assert not st.paper_auto_enabled


def test_status_of_on_raw_entries_shadow_start_is_the_exchange_date() -> None:
    """A pass recorded at 02:00 UTC on Jan 3 is Jan 2 in New York."""
    ev = _ev(holdout=HOLD_PASS).model_dump(mode="json")
    tmp = GateEntry(seq=1, timestamp=datetime(2025, 1, 3, 2, 0, tzinfo=UTC), actor="gov",
                    kind="evaluation", body=ev, prev_hash=GENESIS, hash=GENESIS)  # fmt: skip
    e = tmp.model_copy(update={"hash": tmp.compute_hash()})
    st = _status_of([e], "s1")
    assert st is not None
    assert st.shadow_start == date(2025, 1, 2)


# ===================================================================== enable_paper_auto
T0 = datetime(2026, 12, 21, tzinfo=UTC)


def _queue(clock: FakeClock | None = None) -> ApprovalQueue:
    reg, _ = registry()
    return ApprovalQueue(Registry.from_mapping(registry_config()), reg.audit_log,
                         clock or FakeClock(T0), approvers=["owner", "reviewer"])  # fmt: skip


def _submit(q: ApprovalQueue, requested_by: str = "research-lead") -> str:
    r = q.submit(requested_by=requested_by, action=promotion.PAPER_AUTO_ENABLE,
                 payload={"strategy_id": "s1", "spec_hash": SPEC, "run_config_hash": RUN},
                 reason="fixture")  # fmt: skip
    return r.id


def _enable(q: ApprovalQueue, aid: str, actor: str = "research-lead") -> GateEntry:
    return promotion.enable_paper_auto(actor=actor, approvals=q, approval_id=aid,
                                       strategy_id="s1", spec_hash=SPEC,
                                       run_config_hash=RUN)  # fmt: skip


def _refusals() -> list[str]:
    return [e.outcome for e in _governance_gate_store().audit_log.entries()
            if e.action == "gates.paper_auto_enable"]  # fmt: skip


def _assert_not_enabled() -> None:
    st = gate_status("s1")
    assert st is not None
    assert not st.paper_auto_enabled
    assert not any(e.kind == "paper_auto_enabled" for e in _governance_gate_store().entries())


def test_expired_pending_approval_is_refused() -> None:
    _store_eval(_governance_gate_store(), "s1")
    clock = FakeClock(T0)
    q = _queue(clock)
    aid = _submit(q)
    clock.advance(timedelta(hours=25))  # never decided; TTL is 24h
    with pytest.raises(GateRefusedError):
        _enable(q, aid)
    _assert_not_enabled()
    assert len(_refusals()) == 1


def test_rejected_approval_is_refused() -> None:
    _store_eval(_governance_gate_store(), "s1")
    q = _queue()
    aid = _submit(q)
    q.decide(aid, approver=OWNER, approve=False)
    with pytest.raises(GateRefusedError):
        _enable(q, aid)
    _assert_not_enabled()


def test_approval_requested_by_another_agent_is_refused_and_not_consumed() -> None:
    _store_eval(_governance_gate_store(), "s1")
    q = _queue()
    aid = _submit(q, requested_by="research-sub")
    q.decide(aid, approver=OWNER, approve=True)
    with pytest.raises(GateRefusedError):
        _enable(q, aid, actor="research-lead")
    _assert_not_enabled()
    assert q.get(aid).status.value == "approved"  # a refusal does not burn the approval
    _enable(q, aid, actor="research-sub")  # the real requester can still use it
    st = gate_status("s1")
    assert st is not None
    assert st.paper_auto_enabled


def test_missing_gate_config_refuses_and_keeps_the_approval(gate_paths: Path) -> None:
    _store_eval(_governance_gate_store(), "s1")
    q = _queue()
    aid = _submit(q)
    q.decide(aid, approver=OWNER, approve=True)
    gate_paths.unlink()
    with pytest.raises(GateRefusedError, match="no gate config"):
        _enable(q, aid)
    _assert_not_enabled()
    assert q.get(aid).status.value == "approved"
    assert len(_refusals()) == 1


def test_owner_change_in_config_voids_an_approval_by_the_old_owner(gate_paths: Path) -> None:
    _store_eval(_governance_gate_store(), "s1")
    q = _queue()
    aid = _submit(q)
    q.decide(aid, approver=OWNER, approve=True)
    gate_paths.write_text(json.dumps({**TEST_GATES, "approved_by": "reviewer"}))
    with pytest.raises(GateRefusedError):
        _enable(q, aid)
    _assert_not_enabled()


def test_enable_after_revocation_or_for_a_superseded_spec_is_refused() -> None:
    store = _governance_gate_store()
    _store_eval(store, "s1")
    promotion.revoke_gate(actor="ops", strategy_id="s1", reason="x")
    q = _queue()
    aid = _submit(q)
    q.decide(aid, approver=OWNER, approve=True)
    with pytest.raises(GateRefusedError, match="no active gate pass"):
        _enable(q, aid)
    _store_eval(store, "s1", spec="9" * 64)  # passes again, but with a new spec
    with pytest.raises(GateRefusedError, match="no active gate pass"):
        _enable(q, aid)
    assert q.get(aid).status.value == "approved"


def test_unknown_approval_id_is_refused_without_recording() -> None:
    _store_eval(_governance_gate_store(), "s1")
    with pytest.raises((GateRefusedError, ApprovalError)):
        _enable(_queue(), "no-such-approval")
    _assert_not_enabled()


def test_unknown_approval_id_refusal_is_audited() -> None:
    _store_eval(_governance_gate_store(), "s1")
    with pytest.raises((GateRefusedError, ApprovalError)):
        _enable(_queue(), "no-such-approval")
    assert len(_refusals()) == 1


# ===================================================================== _one_null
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


STEP = timedelta(minutes=1)


def _pool(days: int, bars: int, sym: str = "QQQ") -> list[BarKey]:
    base = [date(2024, 1, 2) + timedelta(days=d) for d in range(days)]
    return [(sym, datetime(d.year, d.month, d.day, 15, m, tzinfo=UTC))
            for d in base for m in range(bars)]  # fmt: skip


def _engine(pool: list[BarKey], per_day: int, hold: int,
            log: list[frozenset[BarKey]] | None = None) -> Callable[[Any], Any]:  # fmt: skip
    """Earliest-wins fake engine (like the real one): enter on a drawn bar if the
    day has room and no trade is open; exit ``hold`` bars after the fill."""

    def run(override: Callable[[Any], bool]) -> tuple[_Result, tuple[float, ...]]:
        trades: list[_Trade] = []
        used: Counter[date] = Counter()
        busy: datetime | None = None
        for sym, ts in pool:
            if busy is not None and ts < busy and ts.date() == busy.date():
                continue
            if override(_Bar(sym, ts)) and used[ts.date()] < per_day:
                exit_ts = ts + STEP * (1 + hold)
                trades.append(_Trade(sym, ts + STEP, exit_ts))
                used[ts.date()] += 1
                busy = exit_ts
        if log is not None:
            log.append(frozenset((t.symbol, t.entry_ts - STEP) for t in trades))
        return _Result(tuple(trades)), tuple(float(len(trades)) for _ in range(2))

    return run


def _draw(  # noqa: PLR0913, PLR0917 - test helper
    seed: str, pool: list[BarKey], k: int, per_day: int, hold: int,
          max_rounds: int = 50) -> tuple[Any, frozenset[BarKey] | None]:  # fmt: skip
    log: list[frozenset[BarKey]] = []
    got = _one_null(_engine(pool, per_day, hold, log), pool=pool, k=k, bar_minutes=1,
                    rng=random.Random(seed), max_rounds=max_rounds,
                    max_per_day=per_day)  # fmt: skip
    return got, (log[-1] if log else None)


def test_one_null_is_deterministic_for_a_seed() -> None:
    pool = _pool(4, 5)
    a = [_draw(f"s{i}", pool, 4, 1, 1) for i in range(30)]
    b = [_draw(f"s{i}", pool, 4, 1, 1) for i in range(30)]
    assert a == b
    assert len({fs for _, fs in a}) > 1  # different seeds actually differ


def test_one_null_returns_k_non_colliding_picks() -> None:
    """Every matched null's final picks all became trades: no two share a day
    (limit 1) and none sits inside another's hold."""
    pool = _pool(4, 6)
    for i in range(200):
        got, final = _draw(f"nc{i}", pool, 4, 1, 2)
        if got is None:
            continue
        assert final is not None
        assert len(final) == 4
        assert len({ts.date() for _, ts in final}) == 4
        _, rnd = got
        assert 1 <= rnd <= 50


def test_one_null_with_holds_and_a_daily_limit_of_two_never_overlaps() -> None:
    pool = _pool(3, 6)
    hold = 2
    for i in range(200):
        got, final = _draw(f"ov{i}", pool, 5, 2, hold)
        if got is None:
            continue
        assert final is not None
        assert len(final) == 5
        by_day = Counter(ts.date() for _, ts in final)
        assert max(by_day.values()) <= 2
        sig = sorted(ts for _, ts in final)
        for x, y in itertools.pairwise(sig):
            if x.date() == y.date():
                assert y >= x + STEP * (1 + hold)  # next signal at or after the exit


def test_one_null_returns_none_when_the_pool_is_exhausted() -> None:
    pool = _pool(1, 4)  # one day, limit 1: two trades are impossible
    for i in range(20):
        got, _ = _draw(f"ex{i}", pool, 2, 1, 0)
        assert got is None


def test_one_null_returns_none_after_max_rounds() -> None:
    pool = _pool(10, 10)

    def reject_all(_override: Any) -> tuple[_Result, tuple[float, ...]]:
        return _Result(()), (0.0, 0.0)  # sizing rejects everything

    got = _one_null(reject_all,  # type: ignore[arg-type]
                     pool=pool, k=3, bar_minutes=1, rng=random.Random(1),
                    max_rounds=3, max_per_day=1)  # fmt: skip
    assert got is None


def test_one_null_rejects_a_trade_that_was_not_drawn() -> None:
    pool = _pool(2, 3)
    stray = _Trade("QQQ", pool[-1][1] + STEP * 100, pool[-1][1] + STEP * 101)

    def run(_override: Any) -> tuple[_Result, tuple[float, ...]]:
        return _Result((stray,)), (0.0, 0.0)

    with pytest.raises(ValueError, match="does not map"):
        _one_null(run,  # type: ignore[arg-type]
                   pool=pool, k=1, bar_minutes=1, rng=random.Random(1), max_rounds=5,
                  max_per_day=1)  # fmt: skip


def test_one_null_k_larger_than_pool_raises() -> None:
    """simulate_nulls checks k <= pool first; _one_null itself does not return None."""
    pool = _pool(1, 2)
    with pytest.raises(ValueError, match=r"larger than population|sample"):
        _draw("big", pool, 3, 1, 0)


def test_collision_tie_break_keeps_the_later_bar_about_half_the_time() -> None:
    """2 days x 2 bars, limit 1, k=2. When both draws land on the same day the
    engine keeps the earlier; the 4D tie-break should keep the later one about
    half of the time (4C kept it never)."""
    pool = _pool(2, 2)
    later_kept = collided = 0
    for i in range(2000):
        rng = random.Random(f"tb{i}")
        first = set(rng.sample(pool, 2))
        if len({ts.date() for _, ts in first}) == 2:
            continue  # no collision on the first draw
        collided += 1
        day = next(iter(first))[1].date()
        late = max(ts for _, ts in first)
        got, final = _draw(f"tb{i}", pool, 2, 1, 0)
        assert got is not None
        assert final is not None
        kept = [ts for _, ts in final if ts.date() == day]
        assert len(kept) == 1
        later_kept += kept[0] == late
    assert collided > 400
    assert 0.4 < later_kept / collided < 0.6
