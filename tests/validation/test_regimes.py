"""Phase 4C: regime slices, only within non-holdout data."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from tests.backtester.helpers import calendar
from tests.validation.synth import weekdays

from kestrel_lake.holdout import HoldoutSealedError
from kestrel_validation.regimes import RegimeConfig, load_regimes, regime_slices
from kestrel_validation.stats import compounded_return


def _cfg(*periods: tuple[str, str, str]) -> RegimeConfig:
    return RegimeConfig.model_validate({
        "periods": [{"name": n, "start": s, "end": e} for n, s, e in periods],
        "approved_by": "t", "set_on": "2026-12-21",
    })  # fmt: skip


def test_owner_periods_load_and_end_before_the_holdout() -> None:
    cfg = load_regimes()
    assert {p.name: (p.start, p.end) for p in cfg.periods} == {
        "q4-2018-selloff": (date(2018, 10, 1), date(2018, 12, 31)),
        "mar-2020-covid-crash": (date(2020, 3, 1), date(2020, 3, 31)),
        "2022-bear-market": (date(2022, 1, 1), date(2022, 12, 31)),
    }


def test_a_period_reaching_the_holdout_is_refused(tmp_path: Path) -> None:
    p = tmp_path / "r.json"
    p.write_text(json.dumps({"periods": [{"name": "late", "start": "2025-01-01",
                                          "end": "2025-06-18"}],
                             "approved_by": "t", "set_on": "2026-12-21"}))  # fmt: skip
    with pytest.raises(HoldoutSealedError, match="late"):
        load_regimes(p)


def test_sessions_in_the_holdout_are_refused() -> None:
    days = weekdays(date(2025, 6, 16), 3)  # 16, 17, 18 (18 = holdout start)
    with pytest.raises(HoldoutSealedError):
        regime_slices(
            days, [0.0] * 3, [], _cfg(("xx", "2020-01-01", "2020-01-31")), calendar=calendar(days)
        )


def test_years_compound_to_the_whole_and_periods_report_coverage() -> None:
    days = weekdays(date(2019, 12, 2), 60)  # Dec 2019 .. Feb 2020
    rets = [0.001 * ((i % 5) - 2) for i in range(60)]
    exits = [days[3], days[40]]
    cfg = _cfg(("before", "2018-01-01", "2018-02-01"), ("part", "2020-02-15", "2020-03-31"),
               ("inside", "2020-01-06", "2020-01-10"))  # fmt: skip
    cal = calendar(weekdays(date(2017, 12, 1), 900))  # covers 2018 through 2021
    out = {s.name: s for s in regime_slices(days, rets, exits, cfg, calendar=cal)}
    assert [s for s in out if out[s].kind == "year"] == ["2019", "2020"]
    total = (1 + out["2019"].total_return) * (1 + out["2020"].total_return) - 1  # type: ignore[operator]
    assert total == pytest.approx(compounded_return(rets))
    assert out["2019"].n_trades == 1
    assert out["2020"].n_trades == 1
    assert out["before"].coverage == "none"
    assert out["before"].sharpe is None
    assert out["before"].total_return is None
    assert out["part"].coverage == "partial"
    assert out["part"].last_session == days[-1]
    assert out["inside"].coverage == "full"
    assert out["inside"].n_sessions == 5


def test_duplicate_period_names_rejected() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        _cfg(("aa", "2020-01-01", "2020-01-02"), ("aa", "2020-02-01", "2020-02-02"))


def test_a_complete_year_starting_on_its_first_session_is_full() -> None:
    """Review finding: Jan 1 is never a session, so date bounds read complete years
    as partial. Coverage uses the calendar's first/last session instead."""
    days = [d for d in weekdays(date(2019, 1, 2), 270) if d.year == 2019]  # Jan 2 .. Dec 31
    cal = calendar([d for d in weekdays(date(2018, 12, 3), 300) if d != date(2019, 1, 1)])
    out = {s.name: s for s in regime_slices(days, [0.0] * len(days), [],
                                            _cfg(("yy", "2019-06-01", "2019-06-30")),
                                            calendar=cal)}  # fmt: skip
    assert out["2019"].coverage == "full"
    assert out["yy"].coverage == "full"  # June 1 2019 is a Saturday
    short = days[:-1]  # ends one session early
    out = {s.name: s for s in regime_slices(short, [0.0] * len(short), [],
                                            _cfg(("yy", "2019-06-01", "2019-06-30")),
                                            calendar=cal)}  # fmt: skip
    assert out["2019"].coverage == "partial"
