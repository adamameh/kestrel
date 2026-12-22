"""Phase 4C known-answer tests on synthetic data, through the real engine:

* noise fails the null comparison;
* a planted edge (drift over minutes 20-30) beats the null distribution and is not
  flagged by perturbation;
* a fragile planted edge (drift in ONE minute bar, a spec that enters exactly
  there) beats the null but IS flagged by perturbation (entry +1 bar is a cliff);
* cost stress degrades monotonically with explicit costs;
* every section is in the ledger, nulls/bootstrap are not trials, perturbation
  variants are, and the weekly cap refuses a sweep as a whole.

Reported numbers (seed 11, 60 sessions, 20 nulls), measured, not tuned: planted
Sharpe 3.67 against null p95 1.17 (p = 1/21, the minimum); fragile 7.91 against
1.11, entry +1 bar degrades 101%; noise p = 0.33.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tests.backtester.helpers import explicit_costs
from tests.validation.helpers import World, register, registry
from tests.validation.synth import window_spec

from kestrel_validation import trials
from kestrel_validation.harness import run_nulls
from kestrel_validation.null import NullSettings
from kestrel_validation.robustness import RobustnessReport, RobustnessSettings, run_robustness

pytestmark = pytest.mark.slow

SETTINGS = RobustnessSettings(seed=11, n_nulls=20, bootstrap_paths=200)
P_MIN = 1 / (SETTINGS.n_nulls + 1)


def _run(w: World, spec: object, **over: object) -> RobustnessReport:
    return run_robustness(**{**w.inputs(spec), "settings": SETTINGS, **over})  # type: ignore[arg-type]


def test_planted_edge_beats_the_null_and_is_not_fragile() -> None:
    reg, _ = registry()
    register(reg)
    r = _run(World(1, 60, drift=0.0006), window_spec(20, 30))
    assert r.errors == {}
    assert r.null is not None
    assert r.null.n_completed == 20
    assert r.null.p_value_sharpe == pytest.approx(P_MIN)  # beats every null
    assert r.null_drop_rate == 0.0
    assert r.to_json()["null_drop_rate"] == 0.0
    assert r.perturbation is not None
    assert r.perturbation.fragile is False
    assert r.perturbation.worst_degradation is not None
    assert r.perturbation.worst_degradation < 0.5
    # Ledger: 1 candidate trial + 14 perturbation trials; nulls/bootstrap are not trials.
    assert reg.key_count() == 1 + r.perturbation.n_run == 15
    assert reg.trial_count() == 1  # parent + variants = one DSR cluster (4D owner)
    tests = sorted(x.test for x in reg.robustness_runs())
    assert tests == ["bootstrap", "cost_stress", "null", "perturbation", "regimes"]
    assert all(x.status == "ok" for x in reg.robustness_runs())
    reg.verify()
    # Regimes: the data is 2024 only, so the 2018/2020/2022 stress periods are n/a.
    assert r.regimes is not None
    by = {s.name: s for s in r.regimes}
    assert by["2024"].n_sessions == 60
    assert by["2022-bear-market"].coverage == "none"
    assert by["2022-bear-market"].sharpe is None
    assert [b.block for b in r.bootstrap or ()] == [5, 10, 20]
    json.loads(r.to_canonical_json())  # serializable report


def test_fragile_planted_edge_is_flagged_by_perturbation() -> None:
    reg, _ = registry()
    register(reg)
    w = World(3, 60, drift=0.004, drift_from=25, drift_to=26)
    r = _run(w, window_spec(25, 26))
    assert r.null is not None
    assert r.null.p_value_sharpe == pytest.approx(P_MIN)
    assert r.perturbation is not None
    assert r.perturbation.fragile is True
    assert "entry.all_of[0].right.value" in r.perturbation.cliffs
    late = next(x for x in r.perturbation.rows
                if x.param == "entry.all_of[0].right.value" and x.step == "+1 bar")  # fmt: skip
    assert late.cliff
    assert (late.degradation or 0) > 0.9


def test_noise_fails_the_null_comparison() -> None:
    reg, _ = registry()
    register(reg)
    ps = []
    for seed in range(20, 26):
        w = World(seed, 40, drift=0.0)
        spec = window_spec(20, 30, strategy_id=f"noise-{seed}")
        cand = w.trial(spec)
        settings = NullSettings(seed=seed, n_nulls=20)
        res = run_nulls(candidate=cand, **w.inputs(spec), settings=settings)
        assert res.p_value_sharpe is not None
        ps.append(res.p_value_sharpe)
    # Under the null P(p <= 1/21) = 1/21; two or more of six would be ~3% likely.
    assert sum(p <= P_MIN + 1e-12 for p in ps) <= 1, ps
    assert sorted(ps)[len(ps) // 2] > 0.2, ps


def test_cost_stress_degrades_with_explicit_costs() -> None:
    reg, _ = registry()
    register(reg)
    w = World(1, 30, drift=0.0006)
    spec = window_spec(20, 30)
    r = _run(w, spec, costs=explicit_costs(spec.universe),
             settings=SETTINGS.model_copy(update={"n_nulls": 2}))  # fmt: skip
    assert r.cost_stress is not None
    rets = [c.total_return for c in r.cost_stress]
    assert [c.stress for c in r.cost_stress] == [1, 2, 3]
    assert rets[0] > rets[1] > rets[2]  # type: ignore[operator]
    assert reg.key_count() == 1 + (r.perturbation.n_run if r.perturbation else 0)
    assert reg.trial_count() == 1


def test_sweep_that_does_not_fit_the_cap_is_refused_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cap = tmp_path / "cap.json"
    cap.write_text(json.dumps({"weekly_global": 10, "weekly_per_family": 10,
                               "approved_by": "t", "set_on": "2026-12-21"}))  # fmt: skip
    monkeypatch.setattr(trials, "CAP_PATH", cap)
    reg, _ = registry()
    register(reg)
    r = _run(World(1, 20, drift=0.0006), window_spec(20, 30),
             settings=SETTINGS.model_copy(update={"n_nulls": 2}))  # fmt: skip
    assert r.perturbation is None
    assert "14 trials refused" in r.errors["perturbation"]
    assert reg.trial_count() == 1  # no partial sweep
    [pert] = [x for x in reg.robustness_runs() if x.test == "perturbation"]
    assert pert.status == "error"
    assert r.null is not None
    assert r.bootstrap is not None
