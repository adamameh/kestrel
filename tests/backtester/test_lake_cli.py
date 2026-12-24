"""kestrel_lake reader + the gated trial CLI (kestrel_validation) over a synthetic lake."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from tests.backtester.helpers import HYP, et

from kestrel_core.adjust import ActionKind
from kestrel_core.market_calendar import MarketCalendar, SessionSpec
from kestrel_ingest.bars import rows_to_table
from kestrel_ingest.lake import write_actions, write_partition, write_sessions
from kestrel_ingest.query import query  # owner/ingest view of the whole lake
from kestrel_lake.reader import calendar_source, load_actions, load_bars, read_sessions
from kestrel_lake.schemas import LakeError
from kestrel_validation import trials
from kestrel_validation.cli import EXIT_REFUSED, EXIT_UNAPPROVED, main

D = Decimal


@pytest.fixture(autouse=True)
def _governance_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(trials, "GOVERNANCE_DIR", tmp_path / "reg")


DAYS = [date(2024, 3, 4), date(2024, 3, 5)]


def make_lake(root: Path) -> None:
    write_sessions(root, [SessionSpec(d, time(9, 30), time(16, 0)) for d in DAYS])
    rows: list[dict[str, Any]] = []
    for d in DAYS:
        t = et(d, 9, 30)
        for i in range(390):
            px = 100.0 + (i % 7) * 0.1
            rows.append({"ts": t + timedelta(minutes=i), "open": px, "high": px + 0.05,
                         "low": px - 0.05, "close": px, "volume": 1000, "trade_count": 50,
                         "vwap": px})  # fmt: skip
    write_partition(root, "QQQ", 2024, rows_to_table(rows))
    write_actions(root, [
        {"id": "d1", "symbol": "QQQ", "type": "cash_dividend", "ex_date": DAYS[1],
         "process_date": DAYS[1], "old_rate": None, "new_rate": None, "cash_rate": 0.55,
         "special": False},
        {"id": "s1", "symbol": "QQQ", "type": "forward_split", "ex_date": date(2030, 1, 2),
         "process_date": None, "old_rate": 1.0, "new_rate": 3.0, "cash_rate": None,
         "special": None},
    ])  # fmt: skip


def test_reader_loads_raw_bars_actions_and_calendar(tmp_path: Path) -> None:
    make_lake(tmp_path)
    bars = load_bars(tmp_path, "QQQ", DAYS[0], DAYS[0])
    assert len(bars) == 390
    assert bars[0].ts == datetime(2024, 3, 4, 14, 30, tzinfo=UTC)
    assert bars[1].close == D("100.1")  # Decimal(repr(float)): no binary noise
    acts = load_actions(tmp_path, ["QQQ"])
    # The 2030 split is in the sealed holdout (Phase 4B): research readers never see it.
    assert [(a.kind, a.cash, a.ratio) for a in acts] == [(ActionKind.DIVIDEND, D("0.55"), None)]
    cal = MarketCalendar(calendar_source(tmp_path))
    assert cal.session_on(date(2024, 3, 4)) is not None
    assert read_sessions(tmp_path)[0].day == DAYS[0]
    divs = query(tmp_path, "SELECT symbol, ex_date, cash_rate FROM dividend_events").to_pylist()
    assert divs == [{"symbol": "QQQ", "ex_date": DAYS[1], "cash_rate": 0.55}]


def test_calendar_gap_fails_safe(tmp_path: Path) -> None:
    gap = [SessionSpec(d, time(9, 30), time(16, 0)) for d in (date(2024, 3, 4), date(2024, 3, 14))]
    write_sessions(tmp_path, gap)
    with pytest.raises(LakeError, match="gap"):
        calendar_source(tmp_path)
    with pytest.raises(LakeError):
        read_sessions(tmp_path / "missing")


def _files(tmp: Path, *, approved: bool) -> list[str]:
    spec = {
        "strategy_id": "fixture-cli", "family_id": "fixture-family", "hypothesis": HYP,
        "universe": ["QQQ"], "bar_minutes": 5,
        "direction": "long",
        "entry": {"all_of": [{"left": {"kind": "price"}, "op": "gt",
                              "right": {"kind": "rolling_high", "period": 3}}]},
        "stop": {"kind": "percent", "pct": "0.5"}, "risk_fraction": "0.005",
        "max_entries_per_day": 3,
    }  # fmt: skip
    risk = {"symbol_buckets": {"QQQ": "equity"}, "bucket_cap_fractions": {"equity": "0.02"},
            "portfolio_cap_fraction": "0.02"}  # fmt: skip
    c = {"commission_bps": "0", "half_spread_bps": "1", "slippage_bps": "1", "sell_fee_bps": "0"}
    costs: dict[str, Any] = {
        "symbols": {"QQQ": c},
        "stale": {"thin_trades_1m": 20, "thin_trades_5m": 60, "thin_multiplier": "2",
                  "gap_multiplier": "2"},
        "approved_by": "test-owner" if approved else None,
        "approved_on": "2026-12-21" if approved else None,
    }  # fmt: skip
    for name, body in (("spec", spec), ("risk", risk), ("costs", costs)):
        (tmp / f"{name}.json").write_text(json.dumps(body))
    return ["run",
            "--spec", str(tmp / "spec.json"), "--risk", str(tmp / "risk.json"),
            "--costs", str(tmp / "costs.json"), "--lake", str(tmp / "lake"),
            "--start", "2024-03-04", "--end", "2024-03-05", "--out", str(tmp / "out")]  # fmt: skip


def test_cli_refuses_unapproved_costs(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    make_lake(tmp_path / "lake")
    assert main(_files(tmp_path, approved=False)) == EXIT_UNAPPROVED
    assert "not approved" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_repo_cost_file_is_owner_approved_and_covers_the_universe() -> None:
    from kestrel_backtester.costs import load_cost_model  # noqa: PLC0415

    repo_costs = Path(__file__).resolve().parents[2] / "config" / "backtest_costs.json"
    m = load_cost_model(repo_costs)
    assert (m.approved_by, str(m.approved_on)) == ("adam", "2026-12-21")
    assert set(m.symbols) == {"QQQ", "XLE", "GLD", "TLT"}


def _register() -> int:
    return main(["register-family", "--id", "fixture-family",
                 "--counterparty", HYP["counterparty"],
                 "--why-persists", HYP["why_persists"]])  # fmt: skip


def test_cli_refuses_unregistered_family(tmp_path: Path) -> None:
    make_lake(tmp_path / "lake")
    assert main(_files(tmp_path, approved=True)) == EXIT_REFUSED
    assert not (tmp_path / "out").exists()


def test_cli_runs_three_stress_levels_on_approved_costs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    make_lake(tmp_path / "lake")
    assert _register() == 0
    assert _register() == EXIT_REFUSED  # families are registered once
    assert main(_files(tmp_path, approved=True)) == 0
    ledger = (tmp_path / "reg" / "ledger.jsonl").read_text().splitlines()
    kinds = [json.loads(x)["kind"] for x in ledger]
    assert kinds == ["family", "trial", "trial", "trial"]
    assert [json.loads(x)["body"]["stress"] for x in ledger[1:]] == [1, 2, 3]
    outs = sorted((tmp_path / "out").rglob("stress_*x.json"))
    assert [p.name for p in outs] == ["stress_1x.json", "stress_2x.json", "stress_3x.json"]
    report = json.loads((outs[0].parent / "diagnostics.json").read_text())
    assert [d["stress"] for d in report] == [1, 2, 3]
    assert "not gates" in report[0]["note"]
    w = report[0]["window"]
    assert f"window: {w['first_day']}..{w['last_day']}, " in capsys.readouterr().out
    one = json.loads(outs[0].read_text())
    assert set(one["stamp"]) == {"git_sha", "spec_hash", "config_hash", "data_hash"}
    assert len(one["stamp"]["git_sha"]) >= 40
