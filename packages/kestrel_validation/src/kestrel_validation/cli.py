"""Operator CLI: ``uv run python -m kestrel_validation <command>`` (local lake only).

  register-family  register a hypothesis family (id + hypothesis text)

Both write only to the governance registry (data/trials/, fixed; not a flag).
  run              run one spec at cost stress 1x, 2x and 3x through ``run_trial``:
                   every run is recorded in the trial registry, and one JSON result
                   per level is written under ``--out``, plus ``diagnostics.json``
                   (kestrel_validation.diagnostics: reports, not gates)

Moved from kestrel_backtester (Phase 4B) so no backtest can run without a trial
record. No network, no cloud, no broker. ``run`` refuses unless the cost file is
owner-approved, the spec's family is registered with the same hypothesis, and the
window ends before the sealed holdout. Indicators warm up inside [start, end].
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from decimal import Decimal
from pathlib import Path

from kestrel_backtester.costs import STRESS_LEVELS, load_cost_model
from kestrel_backtester.engine import BacktestConfig
from kestrel_backtester.record import current_git_sha
from kestrel_core.market_calendar import MarketCalendar
from kestrel_core.risk import RiskBucketConfig
from kestrel_core.strategy_spec import Hypothesis, StrategySpec
from kestrel_lake.holdout import HoldoutSealedError
from kestrel_lake.reader import calendar_source, load_actions, load_bars
from kestrel_validation.diagnostics import diagnose, headline, per_trade
from kestrel_validation.harness import run_trial
from kestrel_validation.trials import RegistryRefusedError, governance_registry

__all__ = ["main"]

REPO = Path(__file__).resolve().parents[4]
EXIT_UNAPPROVED = 2
EXIT_REFUSED = 3


def _register(args: argparse.Namespace) -> int:
    hyp = Hypothesis(counterparty=args.counterparty, why_persists=args.why_persists)
    try:
        e = governance_registry().register_family(
            actor=args.actor, family_id=args.id, hypothesis=hyp
        )
    except RegistryRefusedError as exc:
        print(f"refused: {exc}", file=sys.stderr)  # noqa: T201 - operator CLI
        return EXIT_REFUSED
    print(f"registered family {args.id} (seq {e.seq})")  # noqa: T201
    return 0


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
    registry = governance_registry()
    try:
        bars = {s: load_bars(args.lake, s, start, end) for s in spec.universe}
        actions = load_actions(args.lake, spec.universe)
        calendar = MarketCalendar(calendar_source(args.lake))
        config = BacktestConfig(
            starting_equity=Decimal(args.equity), risk=risk,
            max_gross_leverage=Decimal(args.leverage),
        )  # fmt: skip
        sha = current_git_sha(REPO)
        outcomes = [
            run_trial(
                actor=args.actor,
                spec=spec,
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
    except (RegistryRefusedError, HoldoutSealedError) as exc:
        if isinstance(exc, HoldoutSealedError):  # run_trial audits its own refusals;
            registry.audit_refusal(  # this one may come from the sealed loaders
                actor=args.actor, action="cli.run",
                inputs={"family_id": spec.family_id, "strategy_id": spec.strategy_id,
                        "start": args.start, "end": args.end},
                why=str(exc),
            )  # fmt: skip
        print(f"refused: {exc}", file=sys.stderr)  # noqa: T201
        return EXIT_REFUSED
    st = outcomes[0].result.stamp
    run_dir = args.out / (
        f"{spec.strategy_id}-{st.spec_hash[:8]}-{costs.cost_hash()[:8]}-{st.data_hash[:8]}"
    )
    run_dir.mkdir(parents=True, exist_ok=True)
    for o in outcomes:
        res = o.result
        out = run_dir / f"stress_{res.stress}x.json"
        out.write_text(res.to_json())
        print(  # noqa: T201 - operator CLI
            f"{res.stress}x: {len(res.trades)} trades, ending equity {res.ending_equity}, "
            f"trial seq {o.entry.seq} -> {out}"
        )
        print(f"    {headline(per_trade(res.trades))}")  # noqa: T201
    days = outcomes[0].sessions
    print(f"window: {days[0]}..{days[-1]}, {len(days)} sessions")  # noqa: T201
    report = [diagnose(spec, o.result, o.returns, o.sessions, calendar) for o in outcomes]
    (run_dir / "diagnostics.json").write_text(json.dumps(report, sort_keys=True, indent=1) + "\n")
    if spec.not_live_comparable:
        print(  # noqa: T201
            f"NOT LIVE-COMPARABLE: uses volume ({', '.join(spec.not_live_comparable)}); "
            "history is SIP, live data is IEX only"
        )
    fam = spec.family_id
    print(  # noqa: T201
        f"trials: family {fam} {registry.trial_count(fam)}, global {registry.trial_count()}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="kestrel_validation")
    p.add_argument("--actor", default="owner-cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("register-family", help="register a hypothesis family")
    f.add_argument("--id", required=True)
    f.add_argument("--counterparty", required=True)
    f.add_argument("--why-persists", required=True)
    r = sub.add_parser("run", help="run one spec as trials at 1x/2x/3x costs")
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
    return _register(args) if args.cmd == "register-family" else _run(args)
