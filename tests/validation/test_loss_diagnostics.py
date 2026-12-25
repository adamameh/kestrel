"""Part E of the 2026-12-24 audit: known answers on made-up data. No market data."""

from __future__ import annotations

import json
import math
import random
from datetime import date, time, timedelta
from pathlib import Path

import pytest
from tests.ingest.test_lake_query_quality import session_bars
from tests.models.sims import simulate
from tests.validation.test_guards import ROOT, _imports

from kestrel_core.market_calendar import SessionSpec
from kestrel_ingest.bars import rows_to_table
from kestrel_ingest.lake import write_actions, write_partition, write_sessions
from kestrel_lake.holdout import HoldoutSealedError, load_policy
from kestrel_models import DailySeries, FitError
from kestrel_validation import ladder
from kestrel_validation import loss_diagnostics as ld
from kestrel_validation.forecast_freeze import load_forecasters
from kestrel_validation.forecast_ledger import load_alpha_plan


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
    assert "Holm over 14" in text
    assert "ewma / rv over rolling_std: gain" in text
    json.dumps(r)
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


# ------------------------------------------------------------------ the sealed holdout
CUT = date(2025, 6, 18)
DAYS = [d for i in range(12) if (d := date(2025, 6, 9) + timedelta(i)).weekday() < 5]


def _lake(root: Path, late_price: float | None) -> Path:
    """Made-up bars for four symbols; rows from the cutoff on only with ``late_price``."""
    days = [d for d in DAYS if late_price is not None or d < CUT]
    write_sessions(root, [SessionSpec(d, time(9, 30), time(16, 0)) for d in days])
    for sym in ladder.SYMBOLS:
        prices = [100.0 + i if d < CUT else late_price or 0.0 for i, d in enumerate(days)]
        rows = [r for d, p in zip(days, prices, strict=True) for r in session_bars(d, price=p)]
        write_partition(root, sym, 2025, rows_to_table(rows))
    if late_price is not None:
        write_actions(root, [
            {"id": "late", "symbol": "QQQ", "type": "forward_split", "ex_date": CUT,
             "process_date": CUT, "old_rate": 1.0, "new_rate": 7.0, "cash_rate": None,
             "special": None}])  # fmt: skip
    return root


def test_the_cutoff_in_these_tests_is_the_real_one() -> None:
    assert load_policy().holdout_start == CUT
    assert {d < CUT for d in DAYS} == {True, False}


def test_a_lake_with_later_rows_stops_the_run_before_anything_is_loaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def never(*_a: object, **_k: object) -> None:
        raise AssertionError("bars were loaded")

    monkeypatch.setattr(ladder, "RESEARCH_LAKE", _lake(tmp_path, 98765.0))
    monkeypatch.setattr(ladder, "load_daily", never)
    monkeypatch.setattr(ld, "analyse", never)
    with pytest.raises(SystemExit, match="REFUSED: the research lake holds sealed rows") as e:
        ld.main([])
    assert capsys.readouterr().out == ""
    assert "98765" not in str(e.value)


def test_the_reader_drops_later_rows_even_without_that_stop(tmp_path: Path) -> None:
    clean, poisoned = _lake(tmp_path / "a", None), _lake(tmp_path / "b", 98765.0)
    for sym in ladder.SYMBOLS:
        a, b = ladder.load_daily(sym, clean), ladder.load_daily(sym, poisoned)
        assert a.data_hash() == b.data_hash()
        assert a.days[-1] == date(2025, 6, 17)


def test_the_analysis_refuses_a_series_with_a_sealed_day(monkeypatch: pytest.MonkeyPatch) -> None:
    def never(*_a: object, **_k: object) -> None:
        raise AssertionError("a sealed series was used")

    monkeypatch.setattr(ladder, "walk", never)
    s = DailySeries("QQQ", (date(2025, 6, 17), CUT), (1.0, 98765.0), (1.0, 1.0))
    with pytest.raises(HoldoutSealedError, match="sealed holdout") as e:
        ld.analyse([s], window=1)
    assert "98765" not in str(e.value)


# ------------------------------------------------------------------ live checkpoints
def test_the_live_tests_have_their_real_references_and_family() -> None:
    s = [simulate(k, "garch", 800, f"S{k}") for k in (1, 2)]
    gains, trials = ld.live_improvements(s, 500)
    vol = {f"{m} / {t} over {ref}" for m in ("ewma", "har_rv_log") for t, ref in (
        ("inside_1", "h001_band"), ("inside_165", "h001_band"),
        ("vol_high", "rolling_std"), ("rv", "rolling_std"))}  # fmt: skip
    assert set(gains) == vol | {"base_rate / up over coin_flip"}
    assert trials == 14
    assert trials == sum(len(f.targets) for f in load_forecasters(ld.CONFIG))
    assert {len(v) for v in gains.values()} == {300}


def test_the_replay_uses_nothing_from_the_scored_day_or_later() -> None:
    s = simulate(1, "garch", 700, "A")
    cut = DailySeries("A", s.days[:600], s.ret[:600], s.rv[:600])
    long, _ = ld.live_improvements([s], 500)
    short, _ = ld.live_improvements([cut], 500)
    assert all(long[k][:100] == v for k, v in short.items())


def test_checkpoint_power_is_holm_over_every_trial_at_the_real_alphas() -> None:
    plan = load_alpha_plan()
    assert {c.days: c.alpha for c in plan.checkpoints} == {60: 0.005, 120: 0.015, 250: 0.03}
    x = _noise(1400, 0.0, 3)
    m = math.fsum(x) / len(x)
    gains = {"none": [v - m for v in x], "some": [v + 0.25 for v in _noise(1400, 0.0, 4)],
             "huge": _noise(1400, 2.0, 5)}  # fmt: skip
    none, some, huge = ld.checkpoint_power(gains, 14, plan, paths=200)
    assert none.any_by_end <= 0.05
    assert huge.at == {60: 1.0, 120: 1.0, 250: 1.0}
    assert some.at[60] < some.at[120] < some.at[250] <= some.any_by_end
    one = {"some": gains["some"]}
    (alone,) = ld.checkpoint_power(one, 1, plan, paths=200)
    (family,) = ld.checkpoint_power(one, 14, plan, paths=200)
    assert alone.at[60] > family.at[60]
    with pytest.raises(FitError, match="more tests"):
        ld.checkpoint_power(gains, 2, plan, paths=10)
