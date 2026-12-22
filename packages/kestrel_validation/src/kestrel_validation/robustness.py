"""Phase 4C robustness suite: one entry point, one typed report.

``run_robustness`` runs, for one candidate spec on non-holdout data:

1. Cost stress: the candidate at 1x, 2x and 3x costs through ``run_trial``. It is
   one trial: only the stress multiplier differs (Phase 4B rule).
2. Block bootstrap of the 1x per-session returns at block sizes 5/10/20.
3. Regime slices of the 1x returns: per year and per named stress period.
4. Random-entry nulls (``harness.run_nulls``), each with exactly the candidate's
   trade count.
5. Parameter perturbation: every variant through ``run_trial`` (real trials). The
   whole sweep is checked against the weekly cap first and refused as a whole
   when it does not fit. Under concurrency the cap can still fill mid-sweep; the
   remaining variants are then "refused" rows and ``fragile`` is None (incomplete).

One robustness run per candidate trial: the registry refuses a second ok entry
per (candidate, test), so seeds cannot be shopped. A repeat call is refused before
any null or perturbation work.

Every section writes a ``robustness`` ledger entry, ok or error. A section that
fails is None in the report, with its error in ``errors`` (the UI shows "n/a").
The other sections still run. Nothing here passes or fails a candidate: gates and
thresholds are in the Phase 4D gates (gate_checks.py, config/governance/gates.json).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, TypeVar

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from kestrel_backtester.costs import STRESS_LEVELS, CostModel
from kestrel_backtester.engine import BacktestConfig
from kestrel_core.adjust import CorporateAction
from kestrel_core.bars import Bar
from kestrel_core.market_calendar import MarketCalendar
from kestrel_core.strategy_spec import StrategySpec
from kestrel_validation.bootstrap import (
    BlockBootstrapResult,
    BootstrapSettings,
    block_bootstrap,
    result_sha256,
)
from kestrel_validation.harness import TrialOutcome, run_nulls, run_trial
from kestrel_validation.null import NullResult, NullSettings
from kestrel_validation.perturb import (
    DEFAULT_CLIFF,
    PerturbationReport,
    PerturbationRow,
    perturbations,
    summarize,
)
from kestrel_validation.regimes import RegimeConfig, RegimeSlice, load_regimes, regime_slices
from kestrel_validation.trials import (
    RegistryRefusedError,
    RobustnessBody,
    TrialBody,
    TrialRegistry,
    governance_registry,
)

__all__ = ["CostStressRow", "RobustnessReport", "RobustnessSettings", "run_robustness"]

T = TypeVar("T")
_TESTS: Final = ("cost_stress", "bootstrap", "regimes", "null", "perturbation")


class RobustnessSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seed: int  # required: nulls and bootstrap must be reproducible from the record
    n_nulls: int = Field(default=500, ge=1, le=10_000)
    max_null_rounds: int = Field(default=50, ge=1, le=1_000)
    bootstrap_paths: int = Field(default=2000, ge=10, le=100_000)
    block_sizes: tuple[int, ...] = (5, 10, 20)
    cliff_threshold: float = Field(default=DEFAULT_CLIFF, gt=0, le=1)

    def null(self) -> NullSettings:
        return NullSettings(seed=self.seed, n_nulls=self.n_nulls, max_rounds=self.max_null_rounds)

    def bootstrap(self) -> BootstrapSettings:
        return BootstrapSettings(seed=self.seed, n_paths=self.bootstrap_paths,
                                 block_sizes=self.block_sizes)  # fmt: skip


@dataclass(frozen=True)
class CostStressRow:
    stress: int
    n_trades: int | None
    sharpe: float | None
    total_return: float | None
    ending_equity: str | None

    def as_json(self) -> dict[str, JsonValue]:
        return {"stress": self.stress, "n_trades": self.n_trades, "sharpe": self.sharpe,
                "total_return": self.total_return, "ending_equity": self.ending_equity}  # fmt: skip


@dataclass(frozen=True)
class RobustnessReport:
    family_id: str
    strategy_id: str
    spec_hash: str
    data_hash: str
    cost_hash: str
    run_hash: str
    git_sha: str
    settings: RobustnessSettings
    cost_stress: tuple[CostStressRow, ...] | None
    bootstrap: tuple[BlockBootstrapResult, ...] | None
    regimes: tuple[RegimeSlice, ...] | None
    null: NullResult | None
    perturbation: PerturbationReport | None
    errors: Mapping[str, str] = field(default_factory=dict)

    @property
    def null_drop_rate(self) -> float | None:
        """Share of nulls dropped for not matching the trade count; None = n/a
        (the null section failed). 4D: above a threshold = cannot evaluate."""
        return None if self.null is None else self.null.drop_rate

    def to_json(self) -> dict[str, Any]:
        return {
            "family_id": self.family_id, "strategy_id": self.strategy_id,
            "spec_hash": self.spec_hash, "data_hash": self.data_hash,
            "cost_hash": self.cost_hash, "run_hash": self.run_hash, "git_sha": self.git_sha,
            "settings": self.settings.model_dump(mode="json"),
            "cost_stress": None if self.cost_stress is None
                else [r.as_json() for r in self.cost_stress],
            "bootstrap": None if self.bootstrap is None
                else [b.as_json() for b in self.bootstrap],
            "regimes": None if self.regimes is None else [r.as_json() for r in self.regimes],
            "null": None if self.null is None else self.null.to_json(),
            "null_drop_rate": self.null_drop_rate,
            "perturbation": None if self.perturbation is None else self.perturbation.to_json(),
            "errors": dict(sorted(self.errors.items())),
        }  # fmt: skip

    def to_canonical_json(self) -> str:
        return json.dumps(self.to_json(), sort_keys=True, indent=1)


def _sha(obj: Any) -> str:
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def run_robustness(  # noqa: PLR0913 - keyword-only; every input is part of the record
    *,
    actor: str,
    spec: StrategySpec,
    bars_1m: Mapping[str, Sequence[Bar]],
    actions: Sequence[CorporateAction],
    calendar: MarketCalendar,
    costs: CostModel,
    config: BacktestConfig,
    git_sha: str,
    settings: RobustnessSettings,
    regimes: RegimeConfig | None = None,
) -> RobustnessReport:
    def trial(s: StrategySpec, stress: int) -> TrialOutcome:
        parent = None if s.spec_hash() == spec.spec_hash() else spec.spec_hash()
        return run_trial(actor=actor, spec=s, bars_1m=bars_1m, actions=actions,
                         calendar=calendar, costs=costs, config=config, stress=stress,
                         git_sha=git_sha, perturbation_of=parent)  # fmt: skip

    # 1. Cost stress. The 1x run is the candidate trial every other section keys on;
    # if it fails (refused, sealed data, engine error) there is nothing to report on.
    outs = {k: trial(spec, k) for k in STRESS_LEVELS}
    base = outs[1]
    body = TrialBody.model_validate(base.entry.body)
    reg = governance_registry()
    done = [t for t in _TESTS if reg.robustness_done(body.key, t)]
    if done:
        why = f"candidate already has ok robustness runs ({', '.join(done)}); one per candidate"
        reg.audit_refusal(actor=actor, action="robustness.run_robustness",
                          inputs={"family_id": spec.family_id, "spec_hash": body.spec_hash},
                          why=why)  # fmt: skip
        raise RegistryRefusedError(why)
    errors: dict[str, str] = {}
    key = {"family_id": spec.family_id, "strategy_id": spec.strategy_id,
           "spec_hash": body.spec_hash, "data_hash": body.data_hash,
           "cost_hash": body.cost_hash, "run_hash": body.key[3]}  # fmt: skip

    def record(test: str, params: Mapping[str, JsonValue], summary: Mapping[str, JsonValue],
               sha: str | None, error: str | None = None) -> None:  # fmt: skip
        reg.record_robustness(actor=actor, body=RobustnessBody.model_validate({
            **key, "test": test, "params": dict(params),
            "status": "error" if error else "ok", "error": error,
            "summary": {} if error else dict(summary), "result_sha256": None if error else sha,
        }))  # fmt: skip

    def section(test: str, params: Mapping[str, JsonValue], fn: Callable[[], T],
                summary: Callable[[T], Mapping[str, JsonValue]],
                sha: Callable[[T], str]) -> T | None:  # fmt: skip
        try:
            out = fn()
        except Exception as exc:  # noqa: BLE001 - recorded, reported as n/a, others go on
            msg = f"{type(exc).__name__}: {exc}"[:500]
            errors[test] = msg
            record(test, params, {}, None, msg)
            return None
        record(test, params, summary(out), sha(out))
        return out

    rows = tuple(_cost_row(k, o) for k, o in sorted(outs.items()))
    rows_json: list[JsonValue] = [r.as_json() for r in rows]
    record("cost_stress", {"stress_levels": list(STRESS_LEVELS)},
           {"rows": rows_json}, _sha(rows_json))  # fmt: skip

    # 2. Block bootstrap of daily P&L.
    bs = settings.bootstrap()
    boot = section(
        "bootstrap", bs.as_json(), lambda: block_bootstrap(base.returns, bs),
        lambda r: {"blocks": [b.as_json() for b in r]}, result_sha256,
    )  # fmt: skip

    # 3. Regime slices (non-holdout only; enforced inside).
    # Record the periods actually used (review finding: a caller-passed config was
    # not reproducible from the ledger). A bad owner file fails the section.
    cfg_error = ""
    try:
        cfg: RegimeConfig | None = regimes or load_regimes()
    except Exception as exc:  # noqa: BLE001 - reported below as the section's error
        cfg, cfg_error = None, f"{type(exc).__name__}: {exc}"[:500]
    reg_params: dict[str, JsonValue] = (
        {} if cfg is None else {"periods": [p.model_dump(mode="json") for p in cfg.periods],
                                "source": "caller" if regimes else "config/governance"}
    )  # fmt: skip

    def _regimes() -> tuple[RegimeSlice, ...]:
        if cfg is None:
            raise ValueError(cfg_error)
        exits = [MarketCalendar.exchange_date(t.exit_ts) for t in base.result.trades]
        return regime_slices(base.sessions, base.returns, exits, cfg, calendar=calendar)

    reg_out = section(
        "regimes", reg_params, _regimes,
        lambda r: {"slices": [s.as_json() for s in r]},
        lambda r: _sha([s.as_json() for s in r]),
    )  # fmt: skip

    # 4. Random-entry nulls (run_nulls records its own entry).
    null: NullResult | None
    try:
        null = run_nulls(actor=actor, candidate=base, spec=spec, bars_1m=bars_1m,
                         actions=actions, calendar=calendar, costs=costs, config=config,
                         git_sha=git_sha, settings=settings.null())  # fmt: skip
    except Exception as exc:  # noqa: BLE001 - recorded by run_nulls; others go on
        errors["null"] = f"{type(exc).__name__}: {exc}"[:500]
        null = None

    # 5. Perturbation sweep (real trials, cap-checked as a whole first).
    pert = _perturb(reg=reg, spec=spec, body=body, trial=trial, settings=settings,
                    record=record, errors=errors)  # fmt: skip

    return RobustnessReport(
        family_id=spec.family_id, strategy_id=spec.strategy_id, spec_hash=body.spec_hash,
        data_hash=body.data_hash, cost_hash=body.cost_hash, run_hash=body.key[3],
        git_sha=git_sha, settings=settings, cost_stress=rows, bootstrap=boot,
        regimes=reg_out, null=null, perturbation=pert, errors=errors,
    )  # fmt: skip


def _cost_row(stress: int, o: TrialOutcome) -> CostStressRow:
    m = TrialBody.model_validate(o.entry.body).metrics  # run_trial returned: status ok
    return CostStressRow(
        stress=stress, n_trades=len(o.result.trades), sharpe=None if m is None else m.sharpe,
        total_return=None if m is None else m.total_return,
        ending_equity=str(o.result.ending_equity),
    )  # fmt: skip


def _perturb(  # noqa: PLR0913 - internal step with the shared closures
    *,
    reg: TrialRegistry,
    spec: StrategySpec,
    body: TrialBody,
    trial: Callable[[StrategySpec, int], TrialOutcome],
    settings: RobustnessSettings,
    record: Callable[..., None],
    errors: dict[str, str],
) -> PerturbationReport | None:
    variants = perturbations(spec)
    runnable = [v.spec for v in variants if v.spec is not None]
    params: dict[str, JsonValue] = {"cliff_threshold": settings.cliff_threshold,
                                    "n_variants": len(runnable)}  # fmt: skip
    keys = [(s.spec_hash(), body.data_hash, body.cost_hash, body.key[3]) for s in runnable]
    why = reg.cap_refusal(spec.family_id, keys)
    if why is not None:
        msg = f"RegistryRefusedError: perturbation sweep of {len(keys)} trials refused: {why}"
        errors["perturbation"] = msg[:500]
        record("perturbation", params, {}, None, msg[:500])
        return None
    base_sharpe = body.metrics.sharpe if body.metrics is not None else None
    rows: list[PerturbationRow] = []
    for v in variants:
        if v.spec is None:
            rows.append(PerturbationRow(v.param, v.step, v.base_value, v.new_value,
                                        "skipped", v.skipped))  # fmt: skip
            continue
        try:
            o = trial(v.spec, 1)
        except RegistryRefusedError as exc:  # e.g. the cap filled up mid-sweep: incomplete
            rows.append(PerturbationRow(v.param, v.step, v.base_value, v.new_value, "refused",
                                        str(exc)[:200], v.spec.strategy_id,
                                        v.spec.spec_hash()))  # fmt: skip
            continue
        except Exception as exc:  # noqa: BLE001 - run_trial recorded it as an error trial
            rows.append(PerturbationRow(v.param, v.step, v.base_value, v.new_value, "error",
                                        f"{type(exc).__name__}: {exc}"[:200], v.spec.strategy_id,
                                        v.spec.spec_hash()))  # fmt: skip
            continue
        m = TrialBody.model_validate(o.entry.body).metrics
        rows.append(PerturbationRow(
            v.param, v.step, v.base_value, v.new_value, "ok", None, v.spec.strategy_id,
            v.spec.spec_hash(), len(o.result.trades), None if m is None else m.sharpe,
            None if m is None else m.total_return,
        ))  # fmt: skip
    report = summarize(base_sharpe, rows, settings.cliff_threshold)
    record("perturbation", params, report.summary(), report.sha256())
    return report
