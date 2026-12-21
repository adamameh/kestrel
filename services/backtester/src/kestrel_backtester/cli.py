"""Operator CLI: ``uv run python -m kestrel_backtester run ...`` (local lake only).

Reads the local lake, runs the spec at cost stress 1x, 2x and 3x, and writes one
JSON result per level under ``--out``. No network, no cloud, no broker.

Refuses to run unless the cost file is approved (``approved_by`` and
``approved_on`` set by the owner). Indicators warm up inside [start, end]: the
first sessions produce no entries until enough history exists.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

from kestrel_backtester.costs import STRESS_LEVELS, load_cost_model
from kestrel_backtester.engine import BacktestConfig, run_backtest
from kestrel_backtester.record import current_git_sha
from kestrel_core.market_calendar import MarketCalendar
from kestrel_core.risk import RiskBucketConfig
from kestrel_core.strategy_spec import StrategySpec
from kestrel_lake.reader import calendar_source, load_actions, load_bars

__all__ = ["main"]

REPO = Path(__file__).resolve().parents[4]
EXIT_UNAPPROVED = 2


def _run(args: argparse.Namespace) -> int:
    costs = load_cost_model(args.costs)
    if not costs.approved:
        print(  # noqa: T201 - operator CLI
            f"refusing: {args.costs} is not approved (approved_by/approved_on unset). "
            "The owner approves cost numbers before any real-data backtest.",
            file=sys.stderr,
        )
        return EXIT_UNAPPROVED
    spec = StrategySpec.model_validate_json(args.spec.read_text())
    risk = RiskBucketConfig.model_validate_json(args.risk.read_text())
    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)
    bars = {s: load_bars(args.lake, s, start, end) for s in spec.universe}
    actions = load_actions(args.lake, spec.universe)
    calendar = MarketCalendar(calendar_source(args.lake))
    config = BacktestConfig(
        starting_equity=Decimal(args.equity), risk=risk, max_gross_leverage=Decimal(args.leverage)
    )
    sha = current_git_sha(REPO)
    results = [
        run_backtest(
            spec,
            bars_1m=bars,
            actions=actions,
            calendar=calendar,
            costs=costs,
            config=config,
            stress=k,
            git_sha=sha,
        )
        for k in STRESS_LEVELS
    ]
    st = results[0].stamp
    run_dir = args.out / (
        f"{spec.strategy_id}-{st.spec_hash[:8]}-{costs.cost_hash()[:8]}-{st.data_hash[:8]}"
    )
    run_dir.mkdir(parents=True, exist_ok=True)
    for res in results:
        out = run_dir / f"stress_{res.stress}x.json"
        out.write_text(res.to_json())
        print(  # noqa: T201 - operator CLI
            f"{res.stress}x: {len(res.trades)} trades, ending equity {res.ending_equity} -> {out}"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="kestrel_backtester")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="backtest one spec over the local lake at 1x/2x/3x costs")
    r.add_argument("--spec", type=Path, required=True)
    r.add_argument("--risk", type=Path, required=True, help="RiskBucketConfig JSON")
    r.add_argument("--costs", type=Path, default=REPO / "config" / "backtest_costs.json")
    r.add_argument("--lake", type=Path, default=REPO / "data" / "lake")
    r.add_argument("--start", required=True)
    r.add_argument("--end", required=True)
    r.add_argument("--equity", default="100000")
    r.add_argument("--leverage", default="1")
    r.add_argument("--out", type=Path, default=REPO / "data" / "backtests")
    args = p.parse_args(argv)
    return _run(args)
