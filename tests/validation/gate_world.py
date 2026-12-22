"""Synthetic multi-year lake for the Phase 4D gate tests (no real data, no cloud).

The gates load every input themselves from the lake (``promotion.LAKE_ROOT``), so
these tests write a small Parquet lake in a temp dir:

* in sample: 2018 to mid-2025, two sessions a month by default (``per_month``),
  60 1m bars each (09:30-10:30 sessions); six FULL calendar years (2019-2024);
* holdout: ``HOLDOUT_SESSIONS`` consecutive weekdays from the frozen holdout
  start (2025-06-18), sealed like real data.

The lake's calendar check refuses gaps over 5 days (a real-data invariant tested
in tests/lake). A sparse synthetic calendar needs larger gaps, so the ``lake``
fixture raises that limit for these tests only.

Research flow (``research``): register the family, run a grid of variants (the
search the PBO gate judges), run the candidate's robustness suite, then return
the candidate's 1x trial entry for ``evaluate_candidate``.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from tests.backtester.helpers import explicit_costs, risk
from tests.validation.helpers import GRID, register, registry
from tests.validation.synth import edge_bars, window_spec

from kestrel_backtester.costs import CostModel, load_cost_model
from kestrel_backtester.engine import BacktestConfig
from kestrel_core.market_calendar import MarketCalendar, SessionSpec
from kestrel_core.strategy_spec import StrategySpec
from kestrel_ingest.bars import rows_to_table
from kestrel_ingest.lake import write_partition, write_sessions
from kestrel_lake.reader import calendar_source, load_actions, load_bars
from kestrel_validation import promotion
from kestrel_validation.robustness import RobustnessReport, RobustnessSettings, run_robustness
from kestrel_validation.trials import LedgerEntry

# 2018 and 2025 H1 are partial: the calendar's coverage starts at the first stored
# session and the in-sample window ends before the holdout, so the FULL years are
# 2019-2024 (the calendar must cover Jan 1 and Dec 31 of a year for it to count).
YEARS = range(2018, 2026)
HOLDOUT_START = date(2025, 6, 18)
HOLDOUT_SESSIONS = 36
CLOSE = time(10, 30)
FIRST, LAST = date(2018, 1, 1), HOLDOUT_START - timedelta(days=1)
SETTINGS = RobustnessSettings(seed=11, n_nulls=24, bootstrap_paths=200)
TEST_REGIMES = {
    "periods": [
        {"name": "t-2020-spring", "start": "2020-03-01", "end": "2020-05-31"},
        {"name": "t-2022", "start": "2022-01-01", "end": "2022-12-31"},
    ],
    "approved_by": "test-fixture", "set_on": "2026-12-21",
}  # fmt: skip


def in_sample_days(per_month: int = 2) -> list[date]:
    """``per_month`` weekdays a month (the first on or after the 5th, and the 20th)."""
    out = []
    for y in YEARS:
        for m in range(1, 13):
            for day in (5, 20)[:per_month]:
                d = date(y, m, day)
                while d.weekday() >= 5:
                    d += timedelta(days=1)
                if d < HOLDOUT_START:
                    out.append(d)
    return out


def holdout_days() -> list[date]:
    out: list[date] = []
    d = HOLDOUT_START
    while len(out) < HOLDOUT_SESSIONS:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


Drift = Callable[[date], float]


def write_lake(  # noqa: PLR0913 - test builder with defaults
    root: Path,
    *,
    seed: int,
    drift: Drift,
    holdout_drift: float,
    drift_from: int = 20,
    drift_to: int = 30,
    sd_per_min: float = 0.0005,
    per_month: int = 2,
) -> None:
    """QQQ bars for every in-sample and holdout day; ``drift(day)`` per minute in
    minutes [drift_from, drift_to) of in-sample sessions."""
    days = in_sample_days(per_month) + holdout_days()
    write_sessions(root, [SessionSpec(d, time(9, 30), CLOSE) for d in days])
    bars = []
    for i, d in enumerate(days):
        dr = holdout_drift if d >= HOLDOUT_START else drift(d)
        bars += edge_bars(seed * 1000 + i, [d], drift_per_min=dr, drift_from=drift_from,
                          drift_to=drift_to, sd_per_min=sd_per_min)["QQQ"]  # fmt: skip
    by_year: dict[int, list[dict[str, Any]]] = {}
    for b in bars:
        by_year.setdefault(b.day.year, []).append({
            "ts": b.ts, "open": float(b.open), "high": float(b.high), "low": float(b.low),
            "close": float(b.close), "volume": b.volume, "trade_count": b.trade_count,
            "vwap": None if b.vwap is None else float(b.vwap)})  # fmt: skip
    for y, rows in by_year.items():
        write_partition(root, "QQQ", y, rows_to_table(rows))


def write_costs(path: Path) -> CostModel:
    """Explicit test costs, owner-approved for the fixture."""
    data = json.loads(explicit_costs(["QQQ"]).model_dump_json())
    data.update({"approved_by": "test-fixture", "approved_on": "2026-12-21"})
    path.write_text(json.dumps(data))
    return load_cost_model(path)


@dataclass
class Research:
    """The research side of a run: inputs loaded the same way as the gate job."""

    root: Path

    def inputs(self, spec: StrategySpec) -> dict[str, Any]:
        return {
            "actor": "research-lead", "spec": spec,
            "bars_1m": {s: load_bars(self.root, s, FIRST, LAST) for s in spec.universe},
            "actions": load_actions(self.root, spec.universe),
            "calendar": MarketCalendar(calendar_source(self.root)),
            "costs": load_cost_model(promotion.COSTS_PATH),
            "config": BacktestConfig(starting_equity=Decimal(100000), risk=risk(spec.universe)),
            "git_sha": "test-sha",
        }  # fmt: skip

    def grid(self, family: str, grid: Sequence[tuple[int, int]] = GRID) -> None:
        from kestrel_validation.harness import run_trial  # noqa: PLC0415

        for e, x in grid:
            spec = window_spec(e, x, family_id=family, strategy_id=f"{family}-{e}-{x}")
            run_trial(**self.inputs(spec), stress=1)

    def robustness(self, spec: StrategySpec, **over: Any) -> RobustnessReport:
        if over:
            return run_robustness(**{**self.inputs(spec), "settings": SETTINGS, **over})
        # 4E: governance runs the suite (its inputs, its seed) for a trial it ran.
        from kestrel_validation.harness import run_trial  # noqa: PLC0415

        run_trial(**self.inputs(spec), stress=1)
        e = self.candidate_entry(spec)
        return promotion.run_requested_robustness(actor="research-lead", trial_seq=e.seq,
                                                  trial_hash=e.hash)  # fmt: skip

    def candidate_entry(self, spec: StrategySpec) -> LedgerEntry:
        reg, _ = registry()
        got = [e for e in reg.entries() if e.kind == "trial"
               and e.body.get("spec_hash") == spec.spec_hash()
               and e.body.get("stress") == 1 and e.body.get("status") == "ok"]  # fmt: skip
        return got[-1]

    def full(
        self, spec: StrategySpec, *, family: str, grid: bool = True
    ) -> tuple[LedgerEntry, RobustnessReport]:
        reg, _ = registry()
        if reg.family(family) is None:
            register(reg, family)
        if grid:
            self.grid(family)
        rep = self.robustness(spec)
        return self.candidate_entry(spec), rep


def prepare(tmp_path: Path, monkeypatch: Any) -> Research:
    """Sparse-calendar allowance, governance regimes and approved costs for a test
    (the conftest already points LAKE_ROOT, COSTS_PATH and the gate paths at
    temps)."""
    from kestrel_lake import reader as lake_reader  # noqa: PLC0415
    from kestrel_validation import regimes  # noqa: PLC0415

    monkeypatch.setattr(lake_reader, "MAX_CLOSED_RUN_DAYS", 400)
    rp = tmp_path / "regimes.json"
    rp.write_text(json.dumps(TEST_REGIMES))
    monkeypatch.setattr(regimes, "REGIMES_PATH", rp)
    write_costs(promotion.COSTS_PATH)
    small = {"n_nulls": SETTINGS.n_nulls, "bootstrap_paths": SETTINGS.bootstrap_paths}
    monkeypatch.setattr(promotion, "ROBUSTNESS_DEFAULTS", small)
    return Research(promotion.LAKE_ROOT)


# Measured worlds (seeded, not tuned after the fact; numbers in DECISIONS.md).
PLANTED_SEED, PLANTED_DRIFT, PLANTED_SD = 1, 0.002, 0.002  # drift over minutes 20-30
