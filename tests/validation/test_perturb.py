"""Phase 4C: parameter perturbation enumeration and cliff math (no engine)."""

from __future__ import annotations

from tests.validation.synth import window_spec

from kestrel_validation.perturb import PerturbationRow, perturbations, summarize


def _atr_spec() -> object:
    return window_spec(
        20, 30, bar_minutes=5, stop={"kind": "atr", "period": 14, "multiple": "2"},
        target={"r_multiple": "1.5"}, max_bars_held=4, entry_start_minutes=10,
        entry={"all_of": [
            {"left": {"kind": "sma", "period": 3}, "op": "gt",
             "right": {"kind": "ema", "period": 10}},
            {"left": {"kind": "minutes_since_open"}, "op": "ge",
             "right": {"kind": "const", "value": 20}},
            {"left": {"kind": "ret", "period": 1}, "op": "gt",
             "right": {"kind": "const", "value": 0.0}},
        ]},
    )  # fmt: skip


def test_window_spec_gets_timing_steps_in_bars_and_pct_on_stop() -> None:
    ps = perturbations(window_spec(20, 30))
    got = {(p.param, p.step): p.new_value for p in ps}
    assert got[("entry.all_of[0].right.value", "-2 bars")] == "18.0"
    assert got[("entry.all_of[0].right.value", "+1 bar")] == "21.0"
    assert got[("exit.all_of[0].right.value", "+2 bars")] == "32.0"
    assert got[("stop.pct", "-20%")] == "2.4"
    assert got[("stop.pct", "+20%")] == "3.6"
    skipped = {(p.param, p.step) for p in ps if p.spec is None}
    assert ("entry_start_minutes", "-1 bar") in skipped  # 0 - 1 < 0
    assert ("entry_cutoff_minutes", "-2 bars") in skipped
    assert not any("risk_fraction" in p.param or "max_entries" in p.param for p in ps)
    ids = [p.spec.strategy_id for p in ps if p.spec is not None]
    assert len(ids) == len(set(ids))


def test_atr_spec_perturbs_periods_multiples_and_5m_timing() -> None:
    ps = perturbations(_atr_spec())  # type: ignore[arg-type]
    got = {(p.param, p.step): p for p in ps}
    assert got[("entry.all_of[0].left.period", "-20%")].new_value == "2"  # 2.4 -> 2
    assert got[("entry.all_of[0].left.period", "+20%")].new_value == "4"  # 3.6 -> 4
    assert got[("entry.all_of[0].right.period", "-20%")].new_value == "8"
    assert got[("stop.period", "+20%")].new_value == "17"  # 16.8 -> 17
    assert got[("stop.multiple", "-20%")].new_value == "1.6"
    assert got[("target.r_multiple", "+20%")].new_value == "1.8"
    assert got[("max_bars_held", "-20%")].new_value == "3"  # 3.2 -> 3
    assert got[("entry_start_minutes", "-2 bars")].new_value == "0"  # 10 - 2 x 5m
    assert got[("entry.all_of[1].right.value", "+1 bar")].new_value == "25.0"
    zero = got[("entry.all_of[2].right.value", "-20%")]
    assert zero.spec is None
    assert "zero" in (zero.skipped or "")
    one = perturbations(window_spec(20, 30, entry={"all_of": [
        {"left": {"kind": "ret", "period": 1}, "op": "gt",
         "right": {"kind": "const", "value": 0.5}}]}))  # fmt: skip
    low = next(p for p in one if p.param == "entry.all_of[0].left.period" and p.step == "-20%")
    assert low.spec is None
    assert "schema rejects" in (low.skipped or "")


def _row(sharpe: float | None, param: str = "p", status: str = "ok") -> PerturbationRow:
    return PerturbationRow(param, "+20%", "1", "2", status, sharpe=sharpe)  # type: ignore[arg-type]


def test_cliff_and_fragile_flags() -> None:
    r = summarize(1.0, [_row(0.8, "a"), _row(0.4, "b"), _row(None, "c")], 0.5)
    assert [x.degradation for x in r.rows] == [0.19999999999999996, 0.6, 1.0]
    assert r.cliffs == ("b", "c")
    assert r.fragile is True
    smooth = summarize(1.0, [_row(0.9), _row(0.7)], 0.5)
    assert smooth.cliffs == ()
    assert smooth.fragile is False
    assert smooth.worst_degradation == 0.30000000000000004
    assert summarize(-0.2, [_row(0.1)]).fragile is None  # no edge to degrade: n/a
    assert summarize(None, [_row(0.1)]).rows[0].degradation is None
