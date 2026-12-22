"""The only way research runs a backtest (Phase 4B): ``run_trial``.

It always writes to the governance registry (``governance_registry()``); the
caller cannot choose another one. It refuses (and audits the refusal) when the
spec's family is not registered, its hypothesis differs from the registered one,
or any bar or corporate action is in the sealed holdout.
Otherwise it runs the backtester and ALWAYS appends a trial record, including when
the backtest raises (status "error", then the error is re-raised). A static guard
(tests/validation/test_guards.py) keeps every other source file from calling
``run_backtest``.

Phase 4C: ``run_trial`` also refuses, BEFORE the backtest, a new trial that would
exceed the owner's weekly cap (``record_trial`` re-checks under the lock).
``run_nulls`` runs random-entry null strategies for a candidate that already has an
ok trial with the same inputs, and records one ``robustness`` entry (ok or error).
It is the only caller that passes ``entry_override`` to the backtester.

Phase 4D (promotion only, static guard): ``replay_trial`` re-runs a RECORDED trial
from governance-loaded inputs and refuses unless the result matches the ledger
(data hash, returns hash, trade and session counts). It records nothing: the trial
is already in the ledger. ``holdout_backtest`` runs a spec on bars read through a
live holdout grant; the read itself was recorded by ``promotion.open_holdout``.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from kestrel_backtester.costs import CostModel
from kestrel_backtester.engine import BacktestConfig, BacktestResult, run_backtest
from kestrel_backtester.record import config_hash, data_hash
from kestrel_core.adjust import CorporateAction
from kestrel_core.bars import Bar
from kestrel_core.market_calendar import MarketCalendar
from kestrel_core.signals import EntryOverride, SessionInfo
from kestrel_core.strategy_spec import StrategySpec
from kestrel_lake.holdout import HoldoutSealedError, readable_until
from kestrel_validation.dsr import DsrReport, deflated_sharpe
from kestrel_validation.null import NullResult, NullSettings, simulate_nulls
from kestrel_validation.stats import kurtosis, sharpe, skewness
from kestrel_validation.trials import (
    DependencyMissing,
    LedgerEntry,
    RegistryRefusedError,
    RobustnessBody,
    TrialBody,
    TrialMetrics,
    TrialRegistry,
    governance_registry,
    run_hash,
)

__all__ = [
    "ReplayMismatchError",
    "TrialOutcome",
    "dsr_for",
    "holdout_backtest",
    "replay_trial",
    "returns_sha256",
    "run_nulls",
    "run_trial",
    "session_days",
    "session_returns",
    "variant_returns",
]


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
        returns_sha256=returns_sha256(returns),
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


class TrialFailed(RuntimeError):  # noqa: N818 - names the recorded outcome
    """The backtest failed AND its error trial is recorded (``entry``). A decided
    outcome for the governance drain (4E), unlike a failure to record."""

    def __init__(self, entry: LedgerEntry, message: str) -> None:
        super().__init__(f"trial failed (recorded as seq {entry.seq}): {message}")
        self.entry = entry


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
    perturbation_of: str | None = None,
) -> TrialOutcome:
    """``perturbation_of``: the parent spec hash when this is a perturbation
    variant (verified by the registry; DSR clusters it with the parent)."""
    registry = governance_registry()
    fam = registry.family(spec.family_id)
    if fam is None:
        _refuse(registry, actor, spec, "family not registered")
        raise DependencyMissing(f"family {spec.family_id} is not registered (no test)")
    if fam.hypothesis != spec.hypothesis:
        _refuse(registry, actor, spec, "hypothesis differs from the registered family")
        raise RegistryRefusedError("spec hypothesis differs from its registered family")
    _check_unsealed(registry, actor, spec, bars_1m, actions)
    bars_1m = _universe_bars(spec, bars_1m)  # what the engine reads and stamps
    sessions = session_days(calendar, bars_1m)
    run_cfg = _run_cfg(config, sessions)
    try:
        key = (spec.spec_hash(), _data_hash_of(bars_1m, actions, calendar),
               costs.cost_hash(), run_hash(run_cfg))  # fmt: skip
    except Exception:  # noqa: BLE001 - unhashable input: no key, so assume it is new
        key = (spec.spec_hash(), "unhashable", costs.cost_hash(), run_hash(run_cfg))
    why = registry.cap_refusal(spec.family_id, [key])
    if why is not None:
        _refuse(registry, actor, spec, why)
        raise RegistryRefusedError(why)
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
        "perturbation_of": perturbation_of,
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
        entry = registry.record_trial(actor=actor, body=body)
        raise TrialFailed(entry, f"{type(exc).__name__}: {exc}") from exc
    body = TrialBody.model_validate(
        {**base, "data_hash": result.stamp.data_hash, "status": "ok", "metrics": metrics}
    )
    entry = registry.record_trial(actor=actor, body=body)
    return TrialOutcome(result, tuple(sessions), returns, entry)


def _universe_bars(
    spec: StrategySpec, bars_1m: Mapping[str, Sequence[Bar]]
) -> Mapping[str, Sequence[Bar]]:
    """Only the spec's universe, as the engine stamps it (review finding: extra
    symbols made the pre-check key differ from the recorded one). A missing symbol
    keeps the input whole so the engine raises its own error, recorded as a trial."""
    if all(s in bars_1m for s in spec.universe):
        return {s: bars_1m[s] for s in spec.universe}
    return bars_1m


def returns_sha256(returns: Sequence[float]) -> str:
    blob = json.dumps([repr(r) for r in returns], separators=(",", ":")).encode()
    return hashlib.sha256(blob).hexdigest()


def _check_candidate(registry: TrialRegistry, candidate: TrialOutcome) -> TrialBody:
    """The candidate must be an ok stress-1 trial entry that IS in the governance
    ledger, with returns and trade count matching its recorded metrics (review
    finding: a caller could pair a real entry with other returns)."""
    entry = candidate.entry
    cur = registry.entries()
    if not (1 <= entry.seq <= len(cur)) or cur[entry.seq - 1].hash != entry.hash:
        raise RegistryRefusedError("candidate entry is not in the governance ledger")
    if entry.kind != "trial":
        raise RegistryRefusedError("candidate entry is not a trial")
    body = TrialBody.model_validate(entry.body)
    if body.status != "ok" or body.stress != 1 or body.metrics is None:
        raise RegistryRefusedError("nulls need the candidate's ok stress-1 trial")
    if returns_sha256(candidate.returns) != body.metrics.returns_sha256:
        raise RegistryRefusedError("candidate returns differ from the recorded trial")
    if len(candidate.result.trades) != body.metrics.n_trades:
        raise RegistryRefusedError("candidate trade count differs from the recorded trial")
    if len(candidate.sessions) != body.metrics.n_sessions:
        raise RegistryRefusedError("candidate sessions differ from the recorded trial")
    return body


def _check_unsealed(
    registry: TrialRegistry,
    actor: str,
    spec: StrategySpec,
    bars_1m: Mapping[str, Sequence[Bar]],
    actions: Sequence[CorporateAction],
) -> None:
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


def _run_cfg(config: BacktestConfig, sessions: Sequence[date]) -> dict[str, object]:
    return {**config.as_json(), "first_session": sessions[0].isoformat(),
            "last_session": sessions[-1].isoformat()}  # fmt: skip


def null_runner(  # noqa: PLR0913 - keyword-only; the candidate's exact inputs
    *,
    spec: StrategySpec,
    bars_1m: Mapping[str, Sequence[Bar]],
    actions: Sequence[CorporateAction],
    calendar: MarketCalendar,
    costs: CostModel,
    config: BacktestConfig,
    git_sha: str,
    sessions: Sequence[date],
) -> Callable[[EntryOverride], tuple[BacktestResult, tuple[float, ...]]]:
    """The random-entry backtest used by ``run_nulls`` and by the gate job's
    recomputation (recompute.py): one definition, so both run the same nulls."""

    def backtest(override: EntryOverride) -> tuple[BacktestResult, tuple[float, ...]]:
        res = run_backtest(
            spec, bars_1m=bars_1m, actions=actions, calendar=calendar, costs=costs,
            config=config, stress=1, git_sha=git_sha, entry_override=override,
        )  # fmt: skip
        return res, session_returns(res, sessions)

    return backtest


def run_nulls(  # noqa: PLR0913 - keyword-only; the candidate's exact inputs
    *,
    actor: str,
    candidate: TrialOutcome,
    spec: StrategySpec,
    bars_1m: Mapping[str, Sequence[Bar]],
    actions: Sequence[CorporateAction],
    calendar: MarketCalendar,
    costs: CostModel,
    config: BacktestConfig,
    git_sha: str,
    settings: NullSettings,
) -> NullResult:
    """Random-entry nulls for ``candidate`` (an ok trial run on exactly these inputs,
    at stress 1). Same exits, stop, target, sizing, costs and entry window; each
    null has exactly the candidate's trade count (see ``null.simulate_nulls``).
    Records one ``robustness`` entry, ok or error; nulls are not trials."""
    registry = governance_registry()
    try:
        body = _check_candidate(registry, candidate)
        if registry.robustness_done(body.key, "null"):
            raise RegistryRefusedError(
                "this candidate already has an ok null run (one per candidate: no seed shopping)"
            )
    except RegistryRefusedError as exc:
        _refuse(registry, actor, spec, str(exc))
        raise
    _check_unsealed(registry, actor, spec, bars_1m, actions)
    bars_1m = _universe_bars(spec, bars_1m)
    sessions = session_days(calendar, bars_1m)
    key = (spec.spec_hash(), _data_hash_of(bars_1m, actions, calendar), costs.cost_hash(),
           run_hash(_run_cfg(config, sessions)))  # fmt: skip
    if key != body.key:
        _refuse(registry, actor, spec, "null inputs differ from the candidate's trial")
        raise RegistryRefusedError("null runs must use the candidate trial's exact inputs")

    backtest = null_runner(spec=spec, bars_1m=bars_1m, actions=actions, calendar=calendar,
                           costs=costs, config=config, git_sha=git_sha,
                           sessions=sessions)  # fmt: skip
    rb = {"family_id": spec.family_id, "strategy_id": spec.strategy_id, "spec_hash": key[0],
          "data_hash": key[1], "cost_hash": key[2], "run_hash": key[3], "test": "null",
          "params": settings.as_json()}  # fmt: skip
    try:
        result = simulate_nulls(
            backtest, spec=spec, bars_1m=bars_1m, calendar=calendar,
            candidate=candidate.result, candidate_returns=candidate.returns, settings=settings,
        )  # fmt: skip
    except Exception as exc:
        registry.record_robustness(actor=actor, body=RobustnessBody.model_validate(
            {**rb, "status": "error", "error": f"{type(exc).__name__}: {exc}"[:500]}))  # fmt: skip
        raise
    registry.record_robustness(actor=actor, body=RobustnessBody.model_validate(
        {**rb, "status": "ok", "summary": result.summary(),
         "result_sha256": result.sha256()}))  # fmt: skip
    return result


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


class ReplayMismatchError(RegistryRefusedError):
    """A governance replay does not reproduce the recorded trial."""


def replay_trial(  # noqa: PLR0913 - keyword-only; the recorded trial's inputs
    *,
    body: TrialBody,
    spec: StrategySpec,
    bars_1m: Mapping[str, Sequence[Bar]],
    actions: Sequence[CorporateAction],
    calendar: MarketCalendar,
    costs: CostModel,
    config: BacktestConfig,
) -> tuple[BacktestResult, tuple[date, ...], tuple[float, ...]]:
    """PROMOTION ONLY. Re-run the recorded ok trial ``body`` and prove the inputs
    are the recorded ones. Raises ReplayMismatchError otherwise. No ledger write."""
    if body.status != "ok" or body.metrics is None:
        raise ReplayMismatchError("only an ok trial with metrics can be replayed")
    if spec.spec_hash() != body.spec_hash:
        raise ReplayMismatchError("spec differs from the recorded trial")
    if costs.cost_hash() != body.cost_hash:
        raise ReplayMismatchError("cost model differs from the recorded trial")
    bars_1m = _universe_bars(spec, bars_1m)
    sessions = session_days(calendar, bars_1m)
    if run_hash(_run_cfg(config, sessions)) != body.key[3]:
        raise ReplayMismatchError("run config or session window differs from the recorded trial")
    result = run_backtest(
        spec, bars_1m=bars_1m, actions=actions, calendar=calendar, costs=costs,
        config=config, stress=body.stress, git_sha=body.git_sha,
    )  # fmt: skip
    if result.stamp.data_hash != body.data_hash:
        raise ReplayMismatchError("data differs from the recorded trial (data hash)")
    returns = session_returns(result, sessions)
    m = body.metrics
    if (returns_sha256(returns) != m.returns_sha256 or len(result.trades) != m.n_trades
            or len(sessions) != m.n_sessions):  # fmt: skip
        raise ReplayMismatchError("replay does not reproduce the recorded returns")
    return result, tuple(sessions), returns


def holdout_backtest(  # noqa: PLR0913 - keyword-only
    *,
    spec: StrategySpec,
    bars_1m: Mapping[str, Sequence[Bar]],
    actions: Sequence[CorporateAction],
    calendar: MarketCalendar,
    costs: CostModel,
    config: BacktestConfig,
    stress: int,
    git_sha: str,
    warmup_1m: Mapping[str, Sequence[Bar]],
) -> tuple[BacktestResult, tuple[date, ...], tuple[float, ...]]:
    """PROMOTION ONLY (static guard), inside ``open_holdout``: the bars come from a
    live grant. Not a trial record; the holdout read already counts as one.
    ``warmup_1m``: research bars from before the holdout, for indicators only."""
    bars_1m = _universe_bars(spec, bars_1m)
    sessions = session_days(calendar, bars_1m)
    result = run_backtest(
        spec, bars_1m=bars_1m, actions=actions, calendar=calendar, costs=costs,
        config=config, stress=stress, git_sha=git_sha, warmup_1m=warmup_1m,
    )  # fmt: skip
    return result, tuple(sessions), session_returns(result, sessions)


def variant_returns(  # noqa: PLR0913 - keyword-only
    *,
    spec: StrategySpec,
    bars_1m: Mapping[str, Sequence[Bar]],
    actions: Sequence[CorporateAction],
    calendar: MarketCalendar,
    costs: CostModel,
    config: BacktestConfig,
    sessions: Sequence[date],
    git_sha: str,
) -> tuple[float, ...]:
    """PROMOTION ONLY (static guard). A family variant re-run on the CANDIDATE's
    window, data, costs and run config, as per-session returns over the
    candidate's sessions, for PBO. Not a trial record (the variant already is
    one); the gate job's inputs are governance-loaded."""
    bars_1m = _universe_bars(spec, bars_1m)
    result = run_backtest(
        spec, bars_1m=bars_1m, actions=actions, calendar=calendar, costs=costs,
        config=config, stress=1, git_sha=git_sha,
    )  # fmt: skip
    return session_returns(result, sessions)
