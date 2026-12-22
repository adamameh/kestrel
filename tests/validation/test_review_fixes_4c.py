"""Phase 4C reviewer findings: one test (or more) per fix."""

from __future__ import annotations

import dataclasses
import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from tests.backtester.helpers import risk, zero_costs
from tests.validation.helpers import World, register, registry
from tests.validation.synth import window_spec

from kestrel_backtester.engine import BacktestConfig, run_backtest
from kestrel_core.signals import SignalEngine
from kestrel_executor.signal_path import (
    EntryOverrideInExecutorError,
    build_signal_engine,
    decide,
)
from kestrel_validation import trials
from kestrel_validation.harness import run_nulls
from kestrel_validation.null import NullResult, NullSettings, _blocked
from kestrel_validation.perturb import PerturbationRow, summarize
from kestrel_validation.robustness import RobustnessSettings, run_robustness
from kestrel_validation.trials import RegistryRefusedError, RobustnessBody, TrialBody

NS = NullSettings(seed=3, n_nulls=3)


def _nulls(w: World, spec: Any, cand: Any, **over: Any) -> NullResult:
    return run_nulls(candidate=cand, **{**w.inputs(spec), "settings": NS, **over})


# 1. run_nulls verifies the candidate against the ledger before any backtest.
def test_forged_candidate_returns_are_refused_before_simulation() -> None:
    reg, audit = registry()
    register(reg)
    w = World(1, 10, drift=0.0)
    spec = window_spec(20, 30)
    cand = w.trial(spec)
    forged = dataclasses.replace(cand, returns=tuple(r + 0.01 for r in cand.returns))
    with pytest.raises(RegistryRefusedError, match="returns differ"):
        _nulls(w, spec, forged)
    fewer = dataclasses.replace(
        cand, result=dataclasses.replace(cand.result, trades=cand.result.trades[:-1])
    )
    with pytest.raises(RegistryRefusedError, match="trade count"):
        _nulls(w, spec, fewer)
    fake_entry = cand.entry.model_copy(update={"hash": "f" * 64})
    with pytest.raises(RegistryRefusedError, match="not in the governance ledger"):
        _nulls(w, spec, dataclasses.replace(cand, entry=fake_entry))
    assert reg.robustness_runs() == []
    assert "refused" in audit.entries()[-1].outcome


# 2. One ok null / robustness run per candidate (no seed shopping).
def test_second_null_run_is_refused_and_robustness_rerun_is_refused() -> None:
    reg, _ = registry()
    register(reg)
    w = World(2, 10, drift=0.0)
    spec = window_spec(20, 30)
    cand = w.trial(spec)
    _nulls(w, spec, cand)
    with pytest.raises(RegistryRefusedError, match="no seed shopping"):
        _nulls(w, spec, cand, settings=NullSettings(seed=99, n_nulls=3))
    assert len(reg.robustness_runs()) == 1


def test_run_robustness_twice_is_refused_up_front() -> None:
    reg, _ = registry()
    register(reg)
    w = World(3, 10, drift=0.0006)
    spec = window_spec(20, 30)
    s = RobustnessSettings(seed=1, n_nulls=2, bootstrap_paths=20, block_sizes=(2,))
    run_robustness(**w.inputs(spec), settings=s)
    n = len(reg.entries())
    with pytest.raises(RegistryRefusedError, match="one per candidate"):
        run_robustness(**w.inputs(spec), settings=s.model_copy(update={"seed": 2}))
    new = reg.entries()[n:]
    assert all(e.kind == "trial" for e in new)  # only the free cost-stress reruns
    assert reg.key_count() == 1 + 14  # every variant hits the weekly cap
    assert reg.trial_count() == 1  # but is one DSR cluster with its parent (4D owner)


# 3. Null runs carry a different config hash than the strategy's own run.
def test_null_backtest_stamp_differs_from_the_real_run() -> None:
    w = World(4, 3, drift=0.0)
    spec = window_spec(20, 30)
    kw: dict[str, Any] = {"bars_1m": w.bars, "actions": (), "calendar": w.cal,
                          "costs": zero_costs(spec.universe),
                          "config": BacktestConfig(starting_equity=Decimal(100000),
                                                   risk=risk(spec.universe)),
                          "stress": 1, "git_sha": "t"}  # fmt: skip
    real = run_backtest(spec, **kw)
    null = run_backtest(spec, **kw, entry_override=lambda _: False)
    assert real.stamp.config_hash != null.stamp.config_hash
    assert real.stamp.data_hash == null.stamp.data_hash


# 4. Extra symbols in bars_1m: pre-check key == recorded key; nulls accept it.
def test_extra_symbol_does_not_change_the_trial_key() -> None:
    reg, _ = registry()
    register(reg)
    w = World(5, 10, drift=0.0)
    other = World(6, 10, drift=0.0).bars["QQQ"]
    w.bars["SPY"] = [dataclasses.replace(b, symbol="SPY") for b in other]
    spec = window_spec(20, 30)
    cand = w.trial(spec)
    assert len(reg.trials()) == 1
    w.trial(spec, stress=2)  # free rerun: same key despite the extra symbol
    assert reg.trial_count() == 1
    res = _nulls(w, spec, cand)
    assert res.n_completed == 3


def test_cap_race_after_precheck_is_refused_by_record_trial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    cap = tmp_path / "cap.json"
    cap.write_text('{"weekly_global": 1, "weekly_per_family": 1, "approved_by": "t",'
                   ' "set_on": "2026-12-21"}')  # fmt: skip
    monkeypatch.setattr(trials, "CAP_PATH", cap)
    reg, audit = registry()
    register(reg)
    w = World(7, 5, drift=0.0)
    w.trial(window_spec(20, 30))
    # Simulate a concurrent run that passed the advisory pre-check.
    monkeypatch.setattr(trials.TrialRegistry, "cap_refusal", lambda *_: None)
    with pytest.raises(RegistryRefusedError, match="weekly trial cap"):
        w.trial(window_spec(21, 30))
    assert len(reg.trials()) == 1  # nothing returned, nothing recorded
    assert audit.entries()[-1].action == "trial_registry.trial"
    assert audit.entries()[-1].outcome.startswith("refused: weekly trial cap")


# 5/6. Incomplete or empty sweeps are not judged.
def _row(status: str, sharpe: float | None = 0.9) -> PerturbationRow:
    return PerturbationRow("p", "+20%", "1", "2", status, sharpe=sharpe)  # type: ignore[arg-type]


def test_fragile_is_none_when_refused_or_nothing_ran() -> None:
    assert summarize(1.0, [_row("ok"), _row("refused", None)]).fragile is None
    assert summarize(1.0, [_row("skipped", None)]).fragile is None
    assert summarize(1.0, [_row("ok")]).fragile is False
    rep = summarize(1.0, [_row("ok"), _row("refused", None)])
    assert rep.summary()["n_refused"] == 1
    assert rep.n_run == 1


# 9. The executor re-checks on every decision.
def test_executor_decide_catches_an_override_attached_later() -> None:
    w = World(8, 1, drift=0.0)
    spec = window_spec(20, 30)
    eng = build_signal_engine(spec, "QQQ")
    eng._entry_override = lambda _: True
    with pytest.raises(EntryOverrideInExecutorError):
        decide(eng, w.bars["QQQ"][0], None)
    assert isinstance(eng, SignalEngine)


# 10. Non-finite values never reach the ledger.
def test_non_finite_summary_is_refused_and_null_summary_maps_inf_to_none() -> None:
    with pytest.raises(ValueError, match="inf or NaN"):
        RobustnessBody(family_id="synthetic-open-drift", strategy_id="x1", spec_hash="a" * 64,
                       data_hash="d", cost_hash="c", run_hash="b" * 64, test="null",
                       params={}, status="ok", summary={"x": math.inf})  # fmt: skip
    r = NullResult(k_trades=1, n_eligible=5, candidate_sharpe=math.inf,
                   candidate_total_return=0.1, null_sharpes=(math.inf, 0.5, 1.0),
                   null_total_returns=(0.0, 0.0, 0.0), rounds=(1, 1, 1), n_unmatched=0)  # fmt: skip
    s = r.summary()
    assert s["candidate_sharpe"] is None
    assert s["null_sharpe_p95"] is not None
    assert all(not isinstance(v, float) or math.isfinite(v) for v in s.values())
    assert r.p_value_sharpe == pytest.approx(2 / 4)  # ranking still uses inf


# Missing test: _blocked.
def test_blocked_drops_open_position_bars_and_full_days() -> None:
    t0 = datetime(2024, 1, 2, 15, 0, tzinfo=UTC)
    step = timedelta(minutes=1)
    pool = {("QQQ", t0 + step * i) for i in range(10)} | {("QQQ", t0 + timedelta(days=1))}

    @dataclasses.dataclass
    class T:
        symbol: str
        entry_ts: datetime
        exit_ts: datetime

    @dataclasses.dataclass
    class R:
        trades: tuple[T, ...]

    res = R((T("QQQ", t0 + step * 3, t0 + step * 6),))  # signal bar 2, exits at bar 6
    two_a_day = _blocked(res.trades, pool, 1, max_per_day=2)
    assert two_a_day == {("QQQ", t0 + step * i) for i in (2, 3, 4, 5)}  # [signal, exit)
    one_a_day = _blocked(res.trades, pool, 1, max_per_day=1)
    assert one_a_day == {("QQQ", t0 + step * i) for i in range(10)}  # whole day full
    assert ("QQQ", t0 + timedelta(days=1)) not in one_a_day


def test_regime_params_record_the_periods_used() -> None:
    reg, _ = registry()
    register(reg)
    w = World(9, 10, drift=0.0006)
    s = RobustnessSettings(seed=1, n_nulls=2, bootstrap_paths=20, block_sizes=(2,))
    run_robustness(**w.inputs(window_spec(20, 30)), settings=s)
    [rg] = [x for x in reg.robustness_runs() if x.test == "regimes"]
    assert rg.params["source"] == "config/governance"
    periods = rg.params["periods"]
    assert isinstance(periods, list)
    names = [p["name"] for p in periods if isinstance(p, dict)]
    assert names == ["q4-2018-selloff", "mar-2020-covid-crash", "2022-bear-market"]
    body = TrialBody.model_validate(reg.entries()[1].body)
    assert rg.trial_key == body.key
