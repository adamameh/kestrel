"""Part E of the 2026-12-24 audit: known answers on made-up data. No market data."""

from __future__ import annotations

import math
import random

import pytest
from tests.models.sims import simulate
from tests.validation.test_guards import ROOT, _imports

from kestrel_models import DailySeries, FitError
from kestrel_validation import ladder
from kestrel_validation import loss_diagnostics as ld


def _noise(n: int, mean: float, seed: int) -> list[float]:
    r = random.Random(seed)
    return [r.gauss(mean, 1.0) for _ in range(n)]


def _flat(s: DailySeries, v: float) -> list[float]:
    return [v] * (len(s) - 100)


def test_no_job_ledger_gate_or_scorer_imports_it() -> None:
    files = [p for d in ("packages", "services", "scripts") for p in (ROOT / d).rglob("*.py")]
    assert not [p for p in files if "kestrel_validation.loss_diagnostics" in _imports(p)]


def test_daily_losses_are_the_ladders_and_a_perfect_forecast_loses_nothing() -> None:
    s = [simulate(k, "garch", 300, f"S{k}") for k in (1, 2)]
    out = ld.variance_losses(s, {"perfect": [x.rv[100:] for x in s],
                                 "flat": [_flat(x, 1.0) for x in s]}, 100)  # fmt: skip
    assert out["perfect"] == [0.0] * 200
    assert min(out["flat"]) >= 0
    assert len(out["flat"]) == 200


def test_power_is_the_error_rate_without_an_edge_and_high_with_one() -> None:
    zero = [0.0] * 1400
    x = _noise(1400, 0.0, 3)
    m = math.fsum(x) / len(x)
    none = ld.power([v - m for v in x], zero, paths=600)
    assert none.power < 0.12
    assert none.fail_line < 0
    strong = ld.power(_noise(1400, 0.4, 3), zero, paths=300)
    assert strong.power > 0.95
    assert strong.fail_line > 0


def test_power_from_a_recorded_t() -> None:
    assert ld.power_from_t(0.0, 1377) == pytest.approx(0.05)
    assert ld.power_from_t(4.958, 1377) == pytest.approx(0.83, abs=0.01)
    assert ld.power_from_t(4.012, 1377) == pytest.approx(0.67, abs=0.01)


@pytest.mark.parametrize(("scale", "found"), [(1.0, False), (0.8, True), (1.25, True)])
def test_bias_is_found_only_when_there_is_one(scale: float, *, found: bool) -> None:
    s = [simulate(k, "constant", 1100, f"S{k}") for k in (1, 2)]
    b = ld.bias(s, [_flat(x, scale) for x in s], 100)
    assert b.ratio == pytest.approx(1 / scale, rel=0.02)
    assert b.found is found


def test_window_alone_gives_the_student_t_coverage() -> None:
    s = [simulate(k, "constant", 20_000, f"S{k}") for k in (1, 2)]
    one, wide = ld.coverage(s, shuffles=2)
    assert (one.band, wide.band) == ("inside_1", "inside_165")
    assert one.window_only == pytest.approx(0.6707, abs=1e-4)
    assert wide.window_only == pytest.approx(0.8854, abs=1e-4)
    for c in (one, wide):
        assert c.observed == pytest.approx(c.window_only, abs=0.01)
        assert c.own_returns == pytest.approx(c.window_only, abs=0.01)


def test_a_decay_limit_alarms_about_once_in_two_years() -> None:
    loss = _noise(1400, 1.0, 5)
    limit = ld.decay_limit(loss, paths=400)
    fresh = ld._paths(loss, ld.YEARS_2 + ld.ROLL - 1, 400, 99)
    n = 0
    for row in fresh.tolist():
        i = ld.ROLL
        while i <= len(row):
            if math.fsum(row[i - ld.ROLL : i]) / ld.ROLL > limit:
                n += 1
                i += ld.ROLL
            else:
                i += 1
    assert 0.8 <= n / 400 <= 1.2


def test_ageing_costs_nothing_when_nothing_changes() -> None:
    s = [simulate(1, "garch", 1200, "A")]
    out = ld.ageing("har_rv_log", s, [ladder.walk("har_rv_log", x, 500).forecasts for x in s], 500)
    assert set(out) == {"0-252", "252-504", "504-756"}
    assert all(abs(v) < 0.02 for v in out.values())


def test_the_whole_report_and_the_reproduction_check() -> None:
    s = [simulate(k, "garch", 900, f"S{k}") for k in (1, 2)]
    r = ld.analyse(s, window=500, paths=100, check=lambda _l, _s: None)
    text = "\n".join(ld.lines(r))
    assert "Not a trial, not a gate" in text
    assert "har_rv_log over ewma" in text
    assert len(r["daily_qlike"]["days"]) == len(r["daily_qlike"]["ewma"]) == 400
    with pytest.raises(FitError, match="not the data"):
        ld.analyse(s, window=500, paths=100)


def test_the_recorded_report_opens_no_market_data(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def never(*_a: object) -> None:
        raise AssertionError("market data opened")

    monkeypatch.setattr(ladder, "load_daily", never)
    monkeypatch.setattr(ladder, "refuse_sealed_rows", never)
    assert ld.main(["--recorded"]) == 0
    out = capsys.readouterr().out
    assert "har_rv_log over ewma" in out
    assert "83%" in out
