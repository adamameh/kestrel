"""The only way research runs a backtest (Phase 4B): ``run_trial``.

It always writes to the governance registry (``governance_registry()``); the
caller cannot choose another one. It refuses (and audits the refusal) when the
spec's family is not registered, its hypothesis differs from the registered one,
or any bar or corporate action is in the sealed holdout.
Otherwise it runs the backtester and ALWAYS appends a trial record, including when
the backtest raises (status "error", then the error is re-raised). A static guard
(tests/validation/test_guards.py) keeps every other source file from calling
``run_backtest``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from kestrel_backtester.costs import CostModel
from kestrel_backtester.engine import BacktestConfig, BacktestResult, run_backtest
from kestrel_backtester.record import config_hash, data_hash
from kestrel_core.adjust import CorporateAction
from kestrel_core.bars import Bar
from kestrel_core.market_calendar import MarketCalendar
from kestrel_core.signals import SessionInfo
from kestrel_core.strategy_spec import StrategySpec
from kestrel_lake.holdout import HoldoutSealedError, readable_until
from kestrel_validation.dsr import DsrReport, deflated_sharpe
from kestrel_validation.stats import kurtosis, sharpe, skewness
from kestrel_validation.trials import (
    LedgerEntry,
    RegistryRefusedError,
    TrialBody,
    TrialMetrics,
    TrialRegistry,
    governance_registry,
)

__all__ = ["TrialOutcome", "dsr_for", "run_trial", "session_days", "session_returns"]


@dataclass(frozen=True)
class TrialOutcome:
    result: BacktestResult
    sessions: tuple[date, ...]
    returns: tuple[float, ...]  # per session, aligned with ``sessions``
    entry: LedgerEntry


def session_days(calendar: MarketCalendar, bars_1m: Mapping[str, Sequence[Bar]]) -> list[date]:
    """Every open session from the first to the last day with bars (gaps included),
    the same session list the engine walks."""
    days = [b.day for seq in bars_1m.values() for b in seq]
    if not days:
        raise ValueError("no bars")
    out, d, last = [], min(days), max(days)
    while d <= last:
        if calendar.session_on(d) is not None:
            out.append(d)
        d += timedelta(days=1)
    return out


def session_returns(result: BacktestResult, sessions: Sequence[date]) -> tuple[float, ...]:
    """Net P&L of trades exiting each session over equity at that session's start."""
    pnl: dict[date, Decimal] = dict.fromkeys(sessions, Decimal(0))
    for t in result.trades:
        d = MarketCalendar.exchange_date(t.exit_ts)
        if d not in pnl:
            raise ValueError(f"trade {t.trade_id} exits outside the session list")
        pnl[d] += t.net_pnl
    equity, out = result.starting_equity, []
    for d in sessions:
        out.append(float(pnl[d] / equity))
        equity += pnl[d]
    if equity != result.ending_equity:
        raise ValueError("session P&L does not reconcile with the backtest's ending equity")
    return tuple(out)


def _metrics(result: BacktestResult, returns: Sequence[float]) -> TrialMetrics:
    blob = json.dumps([repr(r) for r in returns], separators=(",", ":")).encode()
    total = float(result.ending_equity / result.starting_equity - 1)
    flat = len(returns) < 2
    return TrialMetrics(
        n_sessions=len(returns),
        n_trades=len(result.trades),
        sharpe=None if flat else sharpe(returns),
        skew=None if flat else skewness(returns),
        kurtosis=None if flat else kurtosis(returns),
        total_return=total,
        ending_equity=result.ending_equity,
        returns_sha256=hashlib.sha256(blob).hexdigest(),
    )


def _refuse(registry: TrialRegistry, actor: str, spec: StrategySpec, why: str) -> None:
    registry.audit_refusal(
        actor=actor, action="harness.run_trial",
        inputs={"family_id": spec.family_id, "strategy_id": spec.strategy_id,
                "spec_hash": spec.spec_hash()},
        why=why,
    )  # fmt: skip


def _data_hash_of(
    bars_1m: Mapping[str, Sequence[Bar]],
    actions: Sequence[CorporateAction],
    calendar: MarketCalendar,
) -> str:
    """The engine's data hash (same sessions), for runs that fail before stamping."""
    days = sorted({b.day for seq in bars_1m.values() for b in seq})
    infos = [SessionInfo.from_calendar(calendar, d) for d in days]
    return data_hash(bars_1m, actions, [s for s in infos if s is not None])


def run_trial(  # noqa: PLR0913 - keyword-only; every input is part of the record
    *,
    actor: str,
    spec: StrategySpec,
    bars_1m: Mapping[str, Sequence[Bar]],
    actions: Sequence[CorporateAction],
    calendar: MarketCalendar,
    costs: CostModel,
    config: BacktestConfig,
    stress: int,
    git_sha: str,
) -> TrialOutcome:
    registry = governance_registry()
    fam = registry.family(spec.family_id)
    if fam is None:
        _refuse(registry, actor, spec, "family not registered")
        raise RegistryRefusedError(f"family {spec.family_id} is not registered (no test)")
    if fam.hypothesis != spec.hypothesis:
        _refuse(registry, actor, spec, "hypothesis differs from the registered family")
        raise RegistryRefusedError("spec hypothesis differs from its registered family")
    cutoff = readable_until()
    assert cutoff is not None  # noqa: S101 - no grant passed, so always a date
    late = [b for seq in bars_1m.values() for b in seq if b.day >= cutoff]
    late_actions = [a for a in actions if a.ex_date >= cutoff]
    if late_actions:
        _refuse(registry, actor, spec, "corporate actions in the sealed holdout")
        raise HoldoutSealedError(
            f"{len(late_actions)} corporate actions on or after {cutoff.isoformat()} (sealed)"
        )
    if late:
        _refuse(registry, actor, spec, "bars in the sealed holdout")
        raise HoldoutSealedError(
            f"{len(late)} bars on or after {cutoff.isoformat()} (sealed holdout); "
            "research trials may not use them"
        )
    sessions = session_days(calendar, bars_1m)
    run_cfg = {**config.as_json(), "first_session": sessions[0].isoformat(),
               "last_session": sessions[-1].isoformat()}  # fmt: skip
    base = {
        "family_id": spec.family_id,
        "strategy_id": spec.strategy_id,
        "spec_hash": spec.spec_hash(),
        "spec": json.loads(spec.canonical_json()),
        "run": run_cfg,
        "stress": stress,
        "git_sha": git_sha,
        "config_hash": config_hash(spec, costs, config.as_json(), stress),
        "cost_hash": costs.cost_hash(),
    }
    try:
        result = run_backtest(
            spec, bars_1m=bars_1m, actions=actions, calendar=calendar, costs=costs,
            config=config, stress=stress, git_sha=git_sha,
        )  # fmt: skip
        returns = session_returns(result, sessions)
        metrics = _metrics(result, returns)
    except Exception as exc:
        # The failed attempt still counts as a trial (owner: pass or fail, recorded).
        try:
            dh = _data_hash_of(bars_1m, actions, calendar)
        except Exception:  # noqa: BLE001 - a bad calendar must not lose the record
            dh = data_hash(bars_1m, actions, [])
        body = TrialBody.model_validate({
            **base, "data_hash": dh, "status": "error",
            "error": f"{type(exc).__name__}: {exc}"[:500],
        })  # fmt: skip
        registry.record_trial(actor=actor, body=body)
        raise
    body = TrialBody.model_validate(
        {**base, "data_hash": result.stamp.data_hash, "status": "ok", "metrics": metrics}
    )
    entry = registry.record_trial(actor=actor, body=body)
    return TrialOutcome(result, tuple(sessions), returns, entry)


def dsr_for(spec: StrategySpec, returns: Sequence[float]) -> DsrReport:
    """DSR of ``returns`` with trial counts and Sharpes read from the governance
    registry (family of ``spec`` and global). The entry point 4D must use."""
    reg: TrialRegistry = governance_registry()
    fam = spec.family_id
    return deflated_sharpe(
        returns,
        family_trials=reg.trial_count(fam), family_sharpes=reg.trial_sharpes(fam),
        global_trials=reg.trial_count(), global_sharpes=reg.trial_sharpes(),
    )  # fmt: skip
