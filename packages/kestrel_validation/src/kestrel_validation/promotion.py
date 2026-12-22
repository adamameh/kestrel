"""The promotion job: sealed-holdout access (Phase 4B) and the gates (Phase 4D).

Phase 4D: ``evaluate_candidate`` is the one way to judge a candidate. Research may
call it, but passes only a ledger reference (trial seq + hash). Every input comes
from governance: the spec, run window and risk config from the trial ledger; the
bars, corporate actions and calendar from the fixed lake (``LAKE_ROOT``); the cost
model from the owner-approved file (``COSTS_PATH``); thresholds from
``config/governance/gates.json``. The candidate and every family variant used for
PBO are replayed and must reproduce their recorded returns exactly. Bootstrap,
null and regime evidence is recomputed by the gate job from the recorded
parameters (4E, recompute.py); perturbation is recomputed from the variant trials.
The holdout is read only after every in-sample gate passes. The result is one
GateRecord appended to the governance gate ledger (``gates.py``).

``enable_paper_auto`` consumes an owner approval for one passed spec hash; only
then may an alert run PAPER_AUTO. ``revoke_gate`` withdraws a pass (fail safe).

Owner rules (Phase 4B): one read per candidate AND one per family. Any further read
in a family needs an owner approval from the approval queue (action
``HOLDOUT_EXTRA_READ``, payload naming the family and candidate). The approval is
checked, consumed (single use, audited by the queue) and recorded on the read.
Every holdout read also counts as a trial in the family and global counts.

``open_holdout`` is the ONLY caller of ``kestrel_lake.holdout.issue_grant`` and of
``TrialRegistry.record_holdout_read`` (static guards). It records the read in the
registry BEFORE unsealing, so a crash mid-read still uses up the candidate's one
read (fail safe), then revokes the grant when the block exits.
"""

from __future__ import annotations

import fcntl
import hashlib
import math
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from kestrel_backtester.costs import CostModel, load_cost_model
from kestrel_backtester.engine import BacktestConfig, BacktestResult
from kestrel_backtester.record import current_git_sha
from kestrel_core.adjust import CorporateAction
from kestrel_core.approvals import ApprovalQueue, ApprovalStatus
from kestrel_core.bars import Bar
from kestrel_core.clock import Clock, SystemClock
from kestrel_core.market_calendar import MarketCalendar, SessionSpec, StaticCalendarSource
from kestrel_core.risk import RiskBucketConfig
from kestrel_core.run_config import run_config_hash
from kestrel_core.strategy_spec import StrategySpec
from kestrel_lake.holdout import HoldoutGrant, issue_grant, load_policy
from kestrel_lake.reader import calendar_source, load_actions, load_bars, read_sessions
from kestrel_lake.split import merge_lakes, post_holdout_files, verify_holdout
from kestrel_models.indicators import WINDOW as INDICATOR_WINDOW
from kestrel_validation import gate_checks as gc
from kestrel_validation import gates as gates_mod
from kestrel_validation.gates import (
    EvaluationBody,
    GateConfig,
    GateEntry,
    GateRefusedError,
    GateResult,
    GateStore,
    HoldoutResult,
    PaperAutoBody,
    RevocationBody,
    Status,
    _governance_gate_store,
    combine,
    holdout_status,
    load_gate_config,
)
from kestrel_validation.gates import _status_of as _status
from kestrel_validation.harness import (
    ReplayMismatchError,
    TrialOutcome,
    dsr_for,
    holdout_backtest,
    replay_trial,
    run_trial,
    variant_returns,
)
from kestrel_validation.perturb import PerturbationRow, perturbations, summarize
from kestrel_validation.recompute import Mismatch, Replayed, recompute
from kestrel_validation.regimes import RegimeConfig, load_regimes
from kestrel_validation.robustness import RobustnessReport, RobustnessSettings, run_robustness
from kestrel_validation.splits import warmup_sessions
from kestrel_validation.stores import cloud, load_store_config
from kestrel_validation.trials import (
    HoldoutReadBody,
    LedgerEntry,
    RegistryRefusedError,
    RobustnessBody,
    TrialBody,
    TrialRegistry,
    candidate_hash,
    governance_registry,
)

__all__ = [
    "HOLDOUT_EXTRA_READ",
    "PAPER_AUTO_ENABLE",
    "HoldoutReader",
    "enable_paper_auto",
    "evaluate_candidate",
    "open_holdout",
    "revoke_gate",
]

HOLDOUT_EXTRA_READ = "holdout_extra_read"
PAPER_AUTO_ENABLE = "paper_auto_enable"
_REPO: Final = Path(__file__).resolve().parents[4]
# Governance-owned inputs; research cannot choose them. Tests point them at temps.
LAKE_ROOT: Path = _REPO / "data" / "lake"
# Clock for approval ages (tests replace it).
CLOCK: Clock = SystemClock()
COSTS_PATH: Path = _REPO / "config" / "backtest_costs.json"
# Robustness settings besides the seed (4E: governance's, not the submitter's).
# Empty = RobustnessSettings defaults (500 nulls, 2000 paths). Tests shrink them.
ROBUSTNESS_DEFAULTS: dict[str, int] = {}


class HoldoutReader:
    """Unsealed lake reads for one candidate, valid only inside ``open_holdout``."""

    def __init__(self, root: Path, grant: HoldoutGrant) -> None:
        self._root = root
        self._grant = grant

    def load_bars(self, symbol: str, start: date, end: date) -> list[Bar]:
        return load_bars(self._root, symbol, start, end, grant=self._grant)

    def load_actions(self, symbols: Iterable[str]) -> list[CorporateAction]:
        return load_actions(self._root, symbols, grant=self._grant)

    def calendar_source(self) -> StaticCalendarSource:
        return calendar_source(self._root, grant=self._grant)

    def sessions(self) -> list[SessionSpec]:
        return read_sessions(self._root, grant=self._grant)


@contextmanager
def open_holdout(
    *,
    actor: str,
    spec: StrategySpec,
    lake_root: Path,
    approvals: ApprovalQueue | None = None,
    approval_id: str | None = None,
) -> Iterator[HoldoutReader]:
    """One holdout read per candidate and per family, recorded in the governance
    registry (the caller cannot pass another). A renamed spec is the same
    candidate. A further read in a family needs ``approvals`` + ``approval_id``:
    an APPROVED owner decision on a request by ``actor`` for exactly this family
    and candidate."""
    registry = governance_registry()
    if registry.family(spec.family_id) is None:
        raise RegistryRefusedError(f"family {spec.family_id} is not registered")
    cand = candidate_hash(spec)
    approved_by: str | None = None
    if approval_id is not None:
        if approvals is None:
            raise RegistryRefusedError("an approval id needs the approval queue")
        req = approvals.get(approval_id)
        expected = {"family_id": spec.family_id, "candidate_hash": cand}
        if (
            req.status is not ApprovalStatus.APPROVED
            or req.action != HOLDOUT_EXTRA_READ
            or req.requested_by != actor
            or {k: req.payload.get(k) for k in expected} != expected
        ):
            registry.audit_refusal(
                actor=actor, action="promotion.open_holdout",
                inputs={"approval_id": approval_id, **expected},
                why="approval does not match this family and candidate",
            )  # fmt: skip
            raise RegistryRefusedError("approval does not cover this family and candidate")
        approved_by = req.decided_by
        approvals.consume(approval_id, agent_id=actor)  # single use, audited
    registry.record_holdout_read(
        actor=actor,
        body=HoldoutReadBody(
            family_id=spec.family_id,
            strategy_id=spec.strategy_id,
            spec_hash=spec.spec_hash(),
            candidate_hash=cand,
            approval_id=approval_id,
            approved_by=approved_by,
        ),
    )
    grant = issue_grant(spec.spec_hash())
    try:
        # 4E: the read is recorded above BEFORE any holdout byte is fetched.
        with _holdout_lake(lake_root) as root:
            yield HoldoutReader(root, grant)
    finally:
        grant.revoke()


class HoldoutFetchError(RuntimeError):
    """The holdout could not be fetched or verified (the read is still spent)."""


@contextmanager
def _holdout_lake(research_root: Path) -> Iterator[Path]:
    """The lake a holdout read runs on.

    ``local`` backend (tests/offline): ``research_root`` itself (a synthetic lake
    that still contains the holdout). ``gcs`` backend: the holdout tree is
    downloaded AS the promotion service account (the only identity with read on
    the holdout bucket) into a private temp dir, verified against its split
    manifest (SHA-256 of every file, nothing unlisted), and merged with the
    research lake there. The temp dir is deleted when the read ends."""
    cfg = load_store_config()
    if cfg.backend == "local":
        yield research_root
        return
    start = load_policy().holdout_start
    leaked = post_holdout_files(research_root, start)
    if leaked:
        # A merged lake would hold duplicate bars, and the research lake must not
        # hold holdout data at all (4E split).
        raise HoldoutFetchError(f"research lake holds holdout rows: {leaked[:3]}")
    with tempfile.TemporaryDirectory(prefix="kestrel-holdout-") as tmp:
        hold = Path(tmp) / "holdout"
        hold.mkdir(mode=0o700)
        cloud().download_tree(cfg, cfg.bucket("holdout"), "promotion", hold)
        problems = verify_holdout(hold)  # every batch against its own manifest
        if problems:
            raise HoldoutFetchError(f"holdout fails its manifests: {problems[:3]}")
        yield merge_lakes(research_root, hold, Path(tmp) / "full")


# =====================================================================
# Phase 4D: promotion gates
# =====================================================================
PASS, FAIL, CE = Status.PASS, Status.FAIL, Status.CANNOT_EVALUATE


class _Inputs:
    """Governance-loaded inputs of one recorded trial (never caller-supplied)."""

    def __init__(self, spec: StrategySpec, body: TrialBody, costs: CostModel) -> None:
        run = body.run
        self.first = date.fromisoformat(str(run["first_session"]))
        self.last = date.fromisoformat(str(run["last_session"]))
        self._bars: dict[str, list[Bar]] = {}
        self.bars = self.bars_for(spec.universe)
        self.actions = load_actions(LAKE_ROOT, spec.universe)
        self.calendar = MarketCalendar(calendar_source(LAKE_ROOT))
        self.costs = costs
        self.config = _config_of(run)

    def bars_for(self, symbols: Iterable[str]) -> dict[str, list[Bar]]:
        """Lake bars over the candidate window (cached per symbol)."""
        for s in symbols:
            if s not in self._bars:
                self._bars[s] = load_bars(LAKE_ROOT, s, self.first, self.last)
        return {s: self._bars[s] for s in symbols}


# =====================================================================
# Phase 4E: governance runs every backtest (owner). Research submits only a
# spec + run config (TrialRequest) or asks for the robustness suite of a trial it
# requested earlier; the governance drain calls these. Inputs (lake, costs,
# calendar), seeds and stress levels are governance's, never the submitter's.
# =====================================================================
class TrialRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    spec: dict[str, JsonValue]
    first_session: date
    last_session: date
    starting_equity: Decimal = Field(gt=0)
    risk: dict[str, JsonValue]
    max_gross_leverage: Decimal = Field(default=Decimal(1), gt=0, le=4)


def governance_seed(key: Sequence[str]) -> int:
    """The null/bootstrap seed of a candidate trial key: derived, never chosen,
    so there is nothing to shop for (4E)."""
    blob = "kestrel-governance-seed:" + "|".join(key)
    return int(hashlib.sha256(blob.encode()).hexdigest()[:8], 16)


def run_requested_trial(*, actor: str, req: TrialRequest) -> TrialOutcome:
    """One stress-1 trial of a submitted request on the governance lake and the
    approved costs. Every request is a recorded trial (ok or error): research
    cannot run unrecorded backtests through governance."""
    spec = StrategySpec.model_validate(req.spec)
    if req.first_session > req.last_session:
        raise RegistryRefusedError("first_session is after last_session")
    if req.last_session >= load_policy().holdout_start:
        raise RegistryRefusedError("requested window reaches the sealed holdout")
    missing = [s for s in spec.universe if not (LAKE_ROOT / "bars_1m" / f"symbol={s}").is_dir()]
    if missing:  # the submitter's error, not the lake's: a decided refusal
        raise RegistryRefusedError(f"symbols not in the research lake: {missing[:5]}")
    config = BacktestConfig(starting_equity=req.starting_equity,
                            risk=RiskBucketConfig.model_validate(req.risk),
                            max_gross_leverage=req.max_gross_leverage)  # fmt: skip
    return run_trial(
        actor=actor, spec=spec,
        bars_1m={s: load_bars(LAKE_ROOT, s, req.first_session, req.last_session)
                 for s in spec.universe},
        actions=load_actions(LAKE_ROOT, spec.universe),
        calendar=MarketCalendar(calendar_source(LAKE_ROOT)),
        costs=load_cost_model(COSTS_PATH), config=config, stress=1, git_sha=_evaluator_sha(),
    )  # fmt: skip


def run_requested_robustness(*, actor: str, trial_seq: int, trial_hash: str) -> RobustnessReport:
    """The full robustness suite (cost stress 1x/2x/3x, block bootstrap, regimes,
    random-entry nulls, perturbation variants) of a recorded candidate trial, on
    governance inputs, with the governance seed and default settings."""
    reg = governance_registry()
    try:
        _, body = _candidate(reg, trial_seq, trial_hash)
    except GateRefusedError as exc:
        raise RegistryRefusedError(str(exc)) from exc
    spec = StrategySpec.model_validate(body.spec)
    costs = load_cost_model(COSTS_PATH)
    if costs.cost_hash() != body.cost_hash:
        raise RegistryRefusedError("trial did not use the approved cost model")
    inp = _Inputs(spec, body, costs)
    return run_robustness(
        actor=actor, spec=spec, bars_1m=inp.bars, actions=inp.actions, calendar=inp.calendar,
        costs=costs, config=inp.config, git_sha=body.git_sha,
        settings=RobustnessSettings(seed=governance_seed(body.key)).model_copy(
            update=ROBUSTNESS_DEFAULTS),
    )  # fmt: skip


def _config_of(run: Mapping[str, JsonValue]) -> BacktestConfig:
    return BacktestConfig(
        starting_equity=Decimal(str(run["starting_equity"])),
        risk=RiskBucketConfig.model_validate(run["risk"]),
        max_gross_leverage=Decimal(str(run["max_gross_leverage"])),
    )


def _run_config_hash(body: TrialBody) -> str:
    c = _config_of(body.run)
    spec = StrategySpec.model_validate(body.spec)
    return run_config_hash(risk_fraction=spec.risk_fraction, risk=c.risk,
                           max_gross_leverage=c.max_gross_leverage,
                           cost_hash=body.cost_hash)  # fmt: skip


def _candidate(reg: TrialRegistry, seq: int, h: str) -> tuple[LedgerEntry, TrialBody]:
    cur = reg.entries()
    if not (1 <= seq <= len(cur)) or cur[seq - 1].hash != h:
        raise GateRefusedError("no such entry in the governance trial ledger")
    e = cur[seq - 1]
    if e.kind != "trial":
        raise GateRefusedError("entry is not a trial")
    body = TrialBody.model_validate(e.body)
    if body.status != "ok" or body.stress != 1 or body.metrics is None:
        raise GateRefusedError("a candidate is an ok stress-1 trial with metrics")
    if any(t.key == body.key and t.perturbation_of is not None
           for t in reg.trials(body.family_id)):  # fmt: skip
        # Reviewer (4D): a variant shares its parent's DSR cluster, so promoting the
        # best of a sweep would hide that selection. Propose it as a new spec instead.
        raise GateRefusedError("candidate was recorded as a perturbation variant")
    return e, body


def _rob(reg: TrialRegistry, body: TrialBody, test: str) -> RobustnessBody | None:
    """The candidate's ok run of ``test``, else its latest error, else None."""
    runs = [r for r in reg.robustness_runs(body.family_id)
            if r.trial_key == body.key and r.test == test]  # fmt: skip
    ok = [r for r in runs if r.status == "ok"]
    return ok[-1] if ok else (runs[-1] if runs else None)


def _ledger_fragile(
    reg: TrialRegistry, spec: StrategySpec, body: TrialBody, cliff: object
) -> bool | None:
    """Reviewer (4D): recompute the perturbation verdict from the variant TRIALS in
    the ledger (each run through run_trial), instead of trusting the recorded
    summary. A missing variant = incomplete sweep (None)."""
    if not isinstance(cliff, float | int) or isinstance(cliff, bool):
        return None
    trials = [t for t in reg.trials(body.family_id)
              if t.stress == 1 and t.perturbation_of == body.spec_hash
              and t.key[1:] == body.key[1:]]  # fmt: skip
    rows = []
    for v in perturbations(spec):
        if v.spec is None:
            rows.append(PerturbationRow(v.param, v.step, v.base_value, v.new_value, "skipped"))
            continue
        got = [t for t in trials if t.spec_hash == v.spec.spec_hash()]
        if not got:
            rows.append(PerturbationRow(v.param, v.step, v.base_value, v.new_value, "refused"))
            continue
        t = got[-1]
        if t.status != "ok" or t.metrics is None:
            rows.append(PerturbationRow(v.param, v.step, v.base_value, v.new_value, "error"))
            continue
        rows.append(PerturbationRow(v.param, v.step, v.base_value, v.new_value, "ok",
                                    sharpe=t.metrics.sharpe))  # fmt: skip
    base = body.metrics.sharpe if body.metrics is not None else None
    return summarize(base, rows, float(cliff)).fragile


def _perturbation_gate(
    reg: TrialRegistry, spec: StrategySpec, body: TrialBody, cfg: GateConfig
) -> GateResult:
    rob = _rob(reg, body, "perturbation")
    g = gc.gate_perturbation(rob, cfg)
    if g.status is Status.CANNOT_EVALUATE or rob is None:
        return g
    ledger = _ledger_fragile(reg, spec, body, rob.params.get("cliff_threshold"))
    if ledger is None or ledger != rob.summary.get("fragile"):
        return g.model_copy(update={
            "status": Status.CANNOT_EVALUATE,
            "detail": f"recorded summary (fragile={rob.summary.get('fragile')}) disagrees "
                      f"with the variant trials in the ledger (fragile={ledger})",
        })  # fmt: skip
    return g


def _stressed(reg: TrialRegistry, body: TrialBody, stress: int) -> TrialBody | None:
    got = [t for t in reg.trials(body.family_id)
           if t.key == body.key and t.stress == stress and t.status == "ok"]  # fmt: skip
    return got[-1] if got else None


def _proposed(reg: TrialRegistry, family_id: str) -> frozenset[str]:
    """Spec hashes of the family that were never recorded as a perturbation variant."""
    trials = reg.trials(family_id)
    variants = {t.spec_hash for t in trials if t.perturbation_of is not None}
    return frozenset(t.spec_hash for t in trials if t.spec_hash not in variants)


def _variants(
    *, reg: TrialRegistry, body: TrialBody, inp: _Inputs, sessions: Sequence[date],
    candidate_returns: tuple[float, ...],
) -> dict[str, tuple[float, ...]]:  # fmt: skip
    """Owner (Phase 4D): EVERY spec the family ever ran with an ok result (any
    window, universe or run config; perturbation variants included), re-run on
    the candidate's window, data, costs and run config. Research cannot pick the
    set. Raises when a variant cannot be re-run (the gate is then CANNOT_EVALUATE)."""
    out: dict[str, tuple[float, ...]] = {body.spec_hash: candidate_returns}
    for t in reg.trials(body.family_id):
        if t.status != "ok" or t.spec_hash in out:
            continue
        spec = StrategySpec.model_validate(t.spec)
        bars = inp.bars_for(spec.universe)
        if missing := sorted(s for s, b in bars.items() if not b):
            # Reviewer (4D): a variant recorded on research-supplied bars for symbols
            # the lake lacks would replay as flat filler.
            raise ValueError(f"variant {t.spec_hash[:12]} universe not in the lake: {missing}")
        out[t.spec_hash] = variant_returns(
            spec=spec, bars_1m=bars,
            actions=load_actions(LAKE_ROOT, spec.universe), calendar=inp.calendar,
            costs=inp.costs, config=inp.config, sessions=sessions, git_sha=body.git_sha,
        )  # fmt: skip
    return out


def _symbol_day_returns(bars: Mapping[str, Sequence[Bar]]) -> dict[str, dict[date, float]]:
    """Open of the first bar to close of the last bar, per symbol and session."""
    out: dict[str, dict[date, float]] = {}
    for sym, seq in bars.items():
        days: dict[date, tuple[Decimal, Decimal]] = {}
        for b in seq:
            o, _ = days.get(b.day, (b.open, b.close))
            days[b.day] = (o, b.close)
        out[sym] = {d: float(c / o - 1) for d, (o, c) in days.items() if o > 0}
    return out


def _trade_keys(result: BacktestResult, bar_minutes: int) -> list[gc.TradeKey]:
    step = timedelta(minutes=bar_minutes)
    return [(t.symbol, MarketCalendar.exchange_date(t.entry_ts - step)) for t in result.trades]


def _pre_gates(body: TrialBody) -> tuple[list[GateResult], CostModel | None]:
    """The approved cost model must be the one the trial used (else 2x of a toy cost
    table would mean nothing)."""
    try:
        costs = load_cost_model(COSTS_PATH)
    except Exception as exc:  # noqa: BLE001 - unreadable = cannot evaluate
        return [
            GateResult(
                name="cost_model_approved",
                status=CE,
                detail=f"approved cost file unreadable: {type(exc).__name__}",
            )
        ], None
    if not costs.approved:
        return [GateResult(name="cost_model_approved", status=CE,
                           detail="cost file is not owner-approved")], None  # fmt: skip
    ok = costs.cost_hash() == body.cost_hash
    res = GateResult(name="cost_model_approved", status=PASS if ok else FAIL,
                     value=body.cost_hash, threshold=costs.cost_hash(),
                     detail="" if ok else "trial did not use the approved cost model")  # fmt: skip
    return [res], costs if ok else None


def _in_sample(  # noqa: PLR0913 - keyword-only; one call site
    *, reg: TrialRegistry, store: GateStore, spec: StrategySpec, body: TrialBody,
    cfg: GateConfig, costs: CostModel,
) -> tuple[list[GateResult], tuple[date, ...], tuple[float, ...], _Inputs | None]:  # fmt: skip
    try:
        inp = _Inputs(spec, body, costs)
        result, sessions, returns = replay_trial(
            body=body, spec=spec, bars_1m=inp.bars, actions=inp.actions,
            calendar=inp.calendar, costs=inp.costs, config=inp.config,
        )  # fmt: skip
    except ReplayMismatchError as exc:
        bad = GateResult(name="inputs_verified", status=FAIL, detail=str(exc)[:500])
        return [bad], (), (), None
    except Exception as exc:  # noqa: BLE001 - lake/calendar unreadable: cannot evaluate
        bad = GateResult(name="inputs_verified", status=CE,
                         detail=f"{type(exc).__name__}: {exc}"[:500])  # fmt: skip
        return [bad], (), (), None
    rsha = body.metrics.returns_sha256 if body.metrics else None
    verified = GateResult(name="inputs_verified", status=PASS, value=rsha,
                          inputs={"data_hash": body.data_hash, "n_sessions": len(sessions),
                                  "n_trades": len(result.trades)})  # fmt: skip
    sr = body.metrics.sharpe if body.metrics else None
    sid = spec.strategy_id

    def regimes_cfg() -> RegimeConfig | None:
        try:
            return load_regimes()
        except Exception:  # noqa: BLE001 - reported by the gate as unreadable
            return None

    def promoted() -> list[tuple[str, Sequence[date], Sequence[float]]]:
        return [(ev.strategy_id, ev.sessions, ev.returns)
                for _, ev in store.promoted() if ev.strategy_id != sid]  # fmt: skip

    rep = Replayed(spec=spec, bars_1m=inp.bars, actions=inp.actions, calendar=inp.calendar,
                   costs=inp.costs, config=inp.config, git_sha=body.git_sha, result=result,
                   sessions=tuple(sessions), returns=tuple(returns))  # fmt: skip
    cache: dict[str, RobustnessBody | None] = {}

    def evidence(test: str) -> RobustnessBody | None:
        """4E (owner): the gate judges the gate job's own recomputation from the
        recorded seed and settings, never the recorded summary (recompute.py)."""
        if test not in cache:
            rec = _rob(reg, body, test)
            cfg_r = regimes_cfg() if test == "regimes" else None
            cache[test] = (
                None
                if rec is None
                else recompute(
                    test, rec, rep, regimes=cfg_r, expected_seed=governance_seed(body.key)
                )
            )
        return cache[test]

    def checked(name: str, test: str, gate: Callable[[], GateResult]) -> GateResult:
        try:
            evidence(test)
        except Mismatch as exc:
            return GateResult(name=name, status=FAIL, detail=str(exc)[:500])
        except Exception as exc:  # noqa: BLE001 - recomputation failed: cannot evaluate
            why = f"{test} recomputation failed: {type(exc).__name__}: {exc}"
            return GateResult(name=name, status=CE, detail=why[:500])
        return gc.guarded(name, gate)

    def null() -> RobustnessBody | None:
        return evidence("null")

    gates = [
        verified,
        gc.guarded("dsr", lambda: gc.gate_dsr(dsr_for(spec, returns), cfg)),
        gc.guarded("pbo", lambda: gc.gate_pbo(_variants(
            reg=reg, body=body, inp=inp, sessions=sessions, candidate_returns=returns,
        ), cfg, candidate=body.spec_hash, proposed=_proposed(reg, body.family_id))),
        gc.guarded("cost_stress", lambda: gc.gate_cost(
            _stressed(reg, body, cfg.cost_stress), inp.config.starting_equity, cfg)),
        gc.guarded("independent_trades", lambda: gc.gate_independent_trades(
            _trade_keys(result, spec.bar_minutes), inp.config.risk.symbol_buckets,
            _symbol_day_returns(inp.bars), cfg)),
        checked("monte_carlo_drawdown", "bootstrap", lambda: gc.gate_monte_carlo(
            evidence("bootstrap"), returns, cfg)),
        gc.guarded("years", lambda: gc.gate_years(sessions, returns, inp.calendar, cfg)),
        checked("random_entry_nulls", "null", lambda: gc.gate_nulls(
            null(), sr if sr is not None else math.nan, cfg)),
        checked("null_drop_rate", "null", lambda: gc.gate_null_drop_rate(null(), cfg)),
        gc.guarded("perturbation", lambda: _perturbation_gate(reg, spec, body, cfg)),
        checked("regimes", "regimes", lambda: gc.gate_regimes(
            evidence("regimes"), regimes_cfg(), cfg)),
        gc.guarded("correlation", lambda: gc.gate_correlation(
            sessions, returns, promoted(), cfg)),
    ]  # fmt: skip
    return gates, sessions, returns, inp


def _warmup_bars(spec: StrategySpec) -> dict[str, list[Bar]]:
    """Research-lake bars from just before the holdout, to fill indicators (owner, F45).
    Read WITHOUT a grant, so the sealed reader itself guarantees they are pre-holdout."""
    start = load_policy().holdout_start
    need = warmup_sessions(spec)
    if spec.uses_daily:
        need = max(need, INDICATOR_WINDOW + 1)  # n returns need n + 1 closes
    days = sorted(s.day for s in read_sessions(LAKE_ROOT) if s.day < start)[-need:]
    if not days or need == 0:
        return {}
    return {s: load_bars(LAKE_ROOT, s, days[0], days[-1]) for s in spec.universe}


def _holdout(  # noqa: PLR0913 - keyword-only; one call site
    *, actor: str, reg: TrialRegistry, spec: StrategySpec, body: TrialBody,
    cfg: GateConfig, inp: _Inputs,
) -> HoldoutResult:  # fmt: skip
    cand = candidate_hash(spec)
    read: tuple[int | None, str | None] = (None, None)
    try:
        with open_holdout(actor=actor, spec=spec, lake_root=LAKE_ROOT) as reader:
            last = [e for e in reg.entries() if e.kind == "holdout_read"
                    and e.body.get("candidate_hash") == cand]  # fmt: skip
            read = (last[-1].seq, last[-1].hash)
            start = load_policy().holdout_start
            days = [s.day for s in reader.sessions() if s.day >= start]
            if not days:
                return HoldoutResult(status=CE, read_seq=read[0], read_hash=read[1],
                                     detail="no holdout sessions in the lake")  # fmt: skip
            bars = {s: reader.load_bars(s, start, days[-1]) for s in spec.universe}
            warm = _warmup_bars(spec)
            actions = reader.load_actions(spec.universe)
            cal = MarketCalendar(reader.calendar_source())
            runs = {k: holdout_backtest(spec=spec, bars_1m=bars, actions=actions, calendar=cal,
                                        costs=inp.costs, config=inp.config, stress=k,
                                        git_sha=body.git_sha, warmup_1m=warm)
                    for k in (1, cfg.cost_stress)}  # fmt: skip
    except RegistryRefusedError as exc:
        return HoldoutResult(status=CE, read_seq=read[0], read_hash=read[1],
                             detail=f"holdout not evaluated: {exc}"[:500])  # fmt: skip
    except Exception as exc:  # noqa: BLE001 - the read is spent; record why it failed
        return HoldoutResult(
            status=CE,
            read_seq=read[0],
            read_hash=read[1],
            detail=f"holdout run failed: {type(exc).__name__}: {exc}"[:500],
        )
    r1, s1, ret1 = runs[1]
    r2 = runs[cfg.cost_stress][0]
    sr = body.metrics.sharpe if body.metrics else None
    gates = [
        gc.guarded("holdout_trades", lambda: gc.gate_holdout_trades(len(r1.trades), cfg)),
        gc.guarded("holdout_cost_stress", lambda: gc.gate_holdout_cost(
            len(r2.trades), r2.ending_equity - r2.starting_equity, cfg.cost_stress, cfg)),
        gc.guarded("holdout_sharpe", lambda: gc.gate_holdout_sharpe(ret1, sr, cfg)),
        gc.guarded("holdout_drawdown", lambda: gc.gate_holdout_drawdown(ret1, cfg)),
    ]  # fmt: skip
    return HoldoutResult(status=holdout_status(gates), read_seq=read[0],
                         read_hash=read[1], first_session=s1[0] if s1 else None,
                         last_session=s1[-1] if s1 else None, gates=tuple(gates))  # fmt: skip


def _evaluator_sha() -> str:
    try:
        return current_git_sha(_REPO)
    except Exception:  # noqa: BLE001 - provenance only; never blocks a verdict
        return "unknown"


def _no_active_pass(strategy_id: str) -> Callable[[Sequence[GateEntry]], None]:
    def check(cur: Sequence[GateEntry]) -> None:
        st = _status(cur, strategy_id)
        if st is not None and st.harness_passed:
            raise GateRefusedError(
                f"{strategy_id} already has an active pass; revoke it before re-evaluating"
            )

    return check


@contextmanager
def _one_evaluation_at_a_time() -> Iterator[None]:
    """Review finding: two correlated candidates evaluated at once could each miss
    the other in the correlation gate. Evaluations hold an exclusive file lock."""
    gates_mod.GATES_DIR.mkdir(parents=True, exist_ok=True)
    with (gates_mod.GATES_DIR / "evaluate.lock").open("a") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def evaluate_candidate(*, actor: str, trial_seq: int, trial_hash: str) -> GateEntry:
    """Judge one recorded candidate trial and append its GateRecord. Returns the
    gate-ledger entry. Raises GateRefusedError (audited) when there is no such
    candidate or it already holds an active pass. One evaluation at a time."""
    with _one_evaluation_at_a_time():
        return _evaluate(actor=actor, trial_seq=trial_seq, trial_hash=trial_hash)


def _evaluate(*, actor: str, trial_seq: int, trial_hash: str) -> GateEntry:
    reg = governance_registry()
    store = _governance_gate_store()
    try:
        reg.verify()
        entry, body = _candidate(reg, trial_seq, trial_hash)
        spec = StrategySpec.model_validate(body.spec)
        _no_active_pass(spec.strategy_id)(store.entries())
    except GateRefusedError as exc:
        store.audit_refusal(actor=actor, action="gates.evaluate",
                            inputs={"trial_seq": trial_seq, "trial_hash": trial_hash},
                            why=str(exc))  # fmt: skip
        raise
    cfg, problem = load_gate_config()
    pre, costs = _pre_gates(body)
    sessions: tuple[date, ...] = ()
    returns: tuple[float, ...] = ()
    holdout: HoldoutResult | None = None
    if cfg is None:
        gates = [GateResult(name="config", status=CE, detail=problem[:500]), *pre]
    elif costs is None:
        gates = pre
    else:
        rest, sessions, returns, inp = _in_sample(reg=reg, store=store, spec=spec, body=body,
                                                  cfg=cfg, costs=costs)  # fmt: skip
        gates = [*pre, *rest]
        if combine([g.status for g in gates]) is PASS and inp is not None:
            holdout = _holdout(actor=actor, reg=reg, spec=spec, body=body, cfg=cfg, inp=inp)
    in_status = combine([g.status for g in gates])
    status = in_status if in_status is not PASS else (holdout.status if holdout else CE)
    try:
        ev = EvaluationBody(
            strategy_id=spec.strategy_id, family_id=spec.family_id, spec_hash=body.spec_hash,
            candidate_hash=candidate_hash(spec), trial_seq=entry.seq, trial_hash=entry.hash,
            data_hash=body.data_hash, cost_hash=body.cost_hash, run_hash=body.key[3],
            run_config_hash=_run_config_hash(body), trial_git_sha=body.git_sha,
            evaluator_git_sha=_evaluator_sha(),
            registry_head=reg.head_hash(),
            config_sha256=None if cfg is None else cfg.sha256(),
            config=None if cfg is None else cfg.model_dump(mode="json"),
            config_problem=problem, in_sample=tuple(gates), in_sample_status=in_status,
            holdout=holdout, status=status, sessions=sessions,
            returns=tuple(r if math.isfinite(r) else 0.0 for r in returns),
        )  # fmt: skip
        return store.append(actor=actor, kind="evaluation", body=ev,
                            check=_no_active_pass(spec.strategy_id))  # fmt: skip
    except Exception as exc:
        # Review finding: never lose a verdict silently, above all after a holdout
        # read. Audit what was decided, then fail loudly (nothing passes).
        store.audit_refusal(
            actor=actor, action="gates.evaluate",
            inputs={"trial_seq": entry.seq, "status": status.value,
                    "holdout_read": holdout is not None and holdout.read_seq is not None,
                    "gates": {g.name: g.status.value for g in gates}},
            why=f"gate record not written: {type(exc).__name__}: {exc}",
        )  # fmt: skip
        raise


def enable_paper_auto(  # noqa: PLR0913 - keyword-only; every binding is explicit
    *, actor: str, approvals: ApprovalQueue, approval_id: str, strategy_id: str,
    spec_hash: str, run_config_hash: str,
) -> GateEntry:  # fmt: skip
    """Consume one OWNER approval (action ``paper_auto_enable``, payload naming
    exactly this strategy, spec hash and run-config hash) for a strategy whose
    current evaluation passed with both. Single use; void once the spec or run
    config changes (a new evaluation or a revocation clears it). An approval
    unused for ``paper_auto_approval_max_days`` after the owner decided it has
    expired (owner, Phase 4D).

    Phase 8 prerequisite (owner): these approvals live in the kestrel-control
    Firestore, writable only by the owner (IAM). Until then the caller supplies
    the queue, which in-process code could forge (DECISIONS.md)."""
    store = _governance_gate_store()
    inputs: dict[str, JsonValue] = {"approval_id": approval_id, "strategy_id": strategy_id,
                                    "spec_hash": spec_hash,
                                    "run_config_hash": run_config_hash}  # fmt: skip

    def refuse(why: str) -> GateRefusedError:
        store.audit_refusal(actor=actor, action="gates.paper_auto_enable", inputs=inputs, why=why)
        return GateRefusedError(why)

    cfg, problem = load_gate_config()
    if cfg is None:
        raise refuse(problem)
    try:
        req = approvals.get(approval_id)
    except Exception as exc:  # unknown id etc.: audited here too (test-writer finding)
        raise refuse(f"approval unreadable: {type(exc).__name__}") from exc
    expected = {"strategy_id": strategy_id, "spec_hash": spec_hash,
                "run_config_hash": run_config_hash}  # fmt: skip
    if (
        req.status is not ApprovalStatus.APPROVED
        or req.action != PAPER_AUTO_ENABLE
        or req.requested_by != actor
        or req.decided_by != cfg.approved_by
        or {k: req.payload.get(k) for k in expected} != expected
    ):
        raise refuse("approval is not an owner paper_auto_enable for this strategy, spec "
                     "and run config")  # fmt: skip
    max_age = timedelta(days=cfg.paper_auto_approval_max_days)
    if req.decided_at is None or CLOCK.now() - req.decided_at > max_age:
        raise refuse(f"approval older than {cfg.paper_auto_approval_max_days} days: expired")
    st = store.status(strategy_id)
    if (st is None or not st.harness_passed or st.spec_hash != spec_hash
            or st.run_config_hash != run_config_hash):  # fmt: skip
        raise refuse("no active gate pass for this exact spec and run config")
    approvals.consume(approval_id, agent_id=actor)  # single use, audited by the queue
    body = PaperAutoBody(strategy_id=strategy_id, spec_hash=spec_hash,
                         run_config_hash=run_config_hash,
                         evaluation_seq=st.evaluation_seq, evaluation_hash=st.evaluation_hash,
                         approval_id=approval_id, approved_by=cfg.approved_by)  # fmt: skip

    def check(cur: Sequence[GateEntry]) -> None:
        now = _status(cur, strategy_id)
        if now is None or now.evaluation_hash != st.evaluation_hash or not now.harness_passed:
            raise GateRefusedError("the gate pass changed before the approval was recorded")
        if any(e.kind == "paper_auto_enabled" and e.body.get("approval_id") == approval_id
               for e in cur):  # fmt: skip
            raise GateRefusedError("approval already used")

    return store.append(actor=actor, kind="paper_auto_enabled", body=body, check=check)


def revoke_gate(*, actor: str, strategy_id: str, reason: str) -> GateEntry:
    """Withdraw a strategy's pass (and any PAPER_AUTO enablement). Fail safe: any
    governance caller may revoke; the actor and reason are recorded."""
    store = _governance_gate_store()

    def check(cur: Sequence[GateEntry]) -> None:
        if _status(cur, strategy_id) is None:
            raise GateRefusedError(f"{strategy_id} has no gate record to revoke")

    return store.append(actor=actor, kind="revocation",
                        body=RevocationBody(strategy_id=strategy_id, reason=reason),
                        check=check)  # fmt: skip
