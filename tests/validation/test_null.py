"""Phase 4C: entry_override hook, random-entry nulls with exact trade counts, and
the executor's refusal of overridden engines."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from tests.backtester.helpers import risk, zero_costs
from tests.validation.helpers import World, register, registry
from tests.validation.synth import window_spec

from kestrel_backtester.engine import BacktestConfig, BacktestResult, run_backtest
from kestrel_core.bars import Bar
from kestrel_core.signals import SessionInfo, SignalAction, SignalEngine
from kestrel_executor.signal_path import (
    EntryOverrideInExecutorError,
    build_signal_engine,
    check_no_entry_override,
)
from kestrel_validation.harness import run_nulls, session_returns
from kestrel_validation.null import NullSettings, eligible_entry_bars, simulate_nulls
from kestrel_validation.trials import RegistryRefusedError


def _decisions(w: World, override: Callable[[Bar], bool] | None) -> list[SignalAction]:
    spec = window_spec(20, 30)
    eng = SignalEngine(spec, "QQQ", entry_override=override)
    day = w.days[0]
    si = SessionInfo.from_calendar(w.cal, day)
    assert si is not None
    eng.start_session(si)
    out = []
    for b in [b for b in w.bars["QQQ"] if b.day == day]:
        out.append(eng.on_bar(b, None).action)  # always flat: shows every entry decision
    return out


def test_override_replaces_only_the_entry_condition() -> None:
    w = World(1, 1, drift=0.0)
    plain = _decisions(w, None)
    assert plain.index(SignalAction.ENTER) == 19  # bar 19 ends at minute 20
    never = _decisions(w, lambda _: False)
    assert SignalAction.ENTER not in never
    always = _decisions(w, lambda _: True)
    assert always.index(SignalAction.ENTER) == 0
    assert always.count(SignalAction.ENTER) == 1  # daily entry limit still applies


def test_executor_path_refuses_an_overridden_engine() -> None:
    spec = window_spec(20, 30)
    assert not build_signal_engine(spec, "QQQ").has_entry_override
    bad = SignalEngine(spec, "QQQ", entry_override=lambda _: True)
    with pytest.raises(EntryOverrideInExecutorError):
        check_no_entry_override(bad)


def _runner(w: World, spec: Any, log: list[BacktestResult]) -> Any:
    sessions = sorted({b.day for b in w.bars["QQQ"]})

    def run(override: Callable[[Bar], bool]) -> tuple[BacktestResult, tuple[float, ...]]:
        res = run_backtest(spec, bars_1m=w.bars, actions=(), calendar=w.cal,
                           costs=zero_costs(spec.universe),
                           config=BacktestConfig(starting_equity=Decimal(100000),
                                                 risk=risk(spec.universe)),
                           stress=1, git_sha="t", entry_override=override)  # fmt: skip
        log.append(res)
        return res, session_returns(res, sessions)

    return run


def test_every_null_has_exactly_the_candidates_trade_count() -> None:
    w = World(3, 25, drift=0.0)
    spec = window_spec(20, 30, max_entries_per_day=2)
    log: list[BacktestResult] = []
    run = _runner(w, spec, log)
    cand, rets = run(lambda b: b.ts.minute in (55, 5) and b.day.day % 2 == 0)  # 2/day, alt days
    log.clear()
    k = len(cand.trades)
    assert k > 10
    res = simulate_nulls(run, spec=spec, bars_1m=w.bars, calendar=w.cal, candidate=cand,
                         candidate_returns=rets,
                         settings=NullSettings(seed=1, n_nulls=8))  # fmt: skip
    assert res.n_completed == 8
    assert res.k_trades == k
    assert res.drop_rate == 0.0
    finals = []
    i = 0
    for r in res.rounds:  # the last backtest of each null is the matched one
        i += r
        finals.append(log[i - 1])
    assert all(len(f.trades) == k for f in finals)
    assert len({tuple(t.entry_ts for t in f.trades) for f in finals}) == 8  # all different
    eligible = set(eligible_entry_bars(spec, w.bars, w.cal))
    one = timedelta(minutes=1)
    assert all((t.symbol, t.entry_ts - one) in eligible for f in finals for t in f.trades)
    assert res.n_eligible == len(eligible)


def test_unmatched_nulls_are_reported_and_left_out() -> None:
    w = World(4, 20, drift=0.0)
    spec = window_spec(20, 30)
    log: list[BacktestResult] = []
    run = _runner(w, spec, log)
    cand, rets = run(lambda b: b.ts.minute == 55)  # one entry every session: K = 20
    res = simulate_nulls(run, spec=spec, bars_1m=w.bars, calendar=w.cal, candidate=cand,
                         candidate_returns=rets,
                         settings=NullSettings(seed=2, n_nulls=5, max_rounds=1))  # fmt: skip
    assert res.n_unmatched == 5
    assert res.n_completed == 0
    assert res.drop_rate == 1.0
    assert res.summary()["drop_rate"] == 1.0
    assert res.p_value_sharpe is None
    assert res.summary()["null_sharpe_p50"] is None


def _null_kwargs(w: World, spec: Any) -> dict[str, Any]:
    kw = w.inputs(spec)
    return {**kw, "settings": NullSettings(seed=3, n_nulls=3)}


def test_run_nulls_records_one_entry_and_does_not_count_as_trials() -> None:
    reg, _ = registry()
    register(reg)
    w = World(5, 15, drift=0.0)
    spec = window_spec(20, 30)
    cand = w.trial(spec)
    before = reg.trial_count()
    res = run_nulls(candidate=cand, **_null_kwargs(w, spec))
    assert reg.trial_count() == before == 1
    [rb] = reg.robustness_runs()
    assert rb.test == "null"
    assert rb.status == "ok"
    assert rb.params == {"seed": 3, "n_nulls": 3, "max_rounds": 50}
    assert rb.summary["k_trades"] == res.k_trades == 15
    assert rb.result_sha256 == res.sha256()
    reg.verify()


def test_run_nulls_refuses_other_inputs_than_the_candidates() -> None:
    reg, audit = registry()
    register(reg)
    w = World(6, 15, drift=0.0)
    spec = window_spec(20, 30)
    cand = w.trial(spec)
    other = World(7, 15, drift=0.0)
    with pytest.raises(RegistryRefusedError, match="exact inputs"):
        run_nulls(candidate=cand, **_null_kwargs(other, spec))
    assert reg.robustness_runs() == []
    assert "refused" in audit.entries()[-1].outcome


def test_failed_null_run_is_recorded_as_error() -> None:
    reg, _ = registry()
    register(reg)
    w = World(8, 5, drift=0.0)
    spec = window_spec(20, 30, entry={"all_of": [
        {"left": {"kind": "minutes_since_open"}, "op": "ge",
         "right": {"kind": "const", "value": 500}}]})  # never enters: K = 0  # fmt: skip
    cand = w.trial(spec)
    assert cand.result.trades == ()
    with pytest.raises(ValueError, match="no trades"):
        run_nulls(candidate=cand, **_null_kwargs(w, spec))
    [rb] = reg.robustness_runs()
    assert rb.status == "error"
    assert "no trades" in (rb.error or "")


def test_robustness_entry_needs_an_ok_trial_of_the_candidate() -> None:
    reg, _ = registry()
    register(reg)
    w = World(9, 5, drift=0.0)
    cand = w.trial(window_spec(20, 30))
    from kestrel_validation.trials import RobustnessBody, TrialBody  # noqa: PLC0415

    body = TrialBody.model_validate(cand.entry.body)
    rb = RobustnessBody(family_id=body.family_id, strategy_id="x1", spec_hash=body.spec_hash,
                        data_hash="other-data", cost_hash=body.cost_hash, run_hash=body.key[3],
                        test="bootstrap", params={}, status="ok")  # fmt: skip
    with pytest.raises(RegistryRefusedError, match="no ok trial"):
        reg.record_robustness(actor="research-lead", body=rb)


def test_eligible_bars_follow_the_entry_window() -> None:
    w = World(10, 2, drift=0.0)
    spec = window_spec(20, 30, entry_start_minutes=10, entry_cutoff_minutes=20)
    bars = eligible_entry_bars(spec, w.bars, w.cal)
    per_day = {d: [ts for _, ts in bars if ts.date() == d] for d in w.days}
    assert all(len(v) == len(per_day[w.days[0]]) for v in per_day.values())
    assert date(2024, 1, 2) in per_day
    mins = sorted({(ts.hour * 60 + ts.minute) - (14 * 60 + 30) for _, ts in bars})
    assert mins[0] == 9  # bar 9 ends at minute 10 (entry start)
    assert mins[-1] < 40  # minutes to close must stay above the 20-minute cutoff
