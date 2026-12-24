"""Promotion gate config, results and the append-only gate ledger (Phase 4D).

Governance-owned (rule 12). An evaluation is requested through
``kestrel_validation.promotion.evaluate_candidate`` (a governance job; research
source may not import promotion yet: the Phase 5 request path is a follow-up),
and no other code builds or writes a gate store: ``_governance_gate_store`` is
called only by ``promotion`` and ``gate_status`` (static guard).

The gate ledger is a hash-chained JSONL file in the fixed ``GATES_DIR``. Three
kinds of entry:

* ``evaluation``          one GateRecord: every gate's result with its inputs,
                          the holdout result, and the overall status.
* ``paper_auto_enabled``  an owner approval (``paper_auto_enable``) consumed for
                          exactly one passed spec hash.
* ``revocation``          withdraws a strategy's pass (fail safe: any governance
                          caller may revoke; the reason is recorded).

As with the trial registry, every append writes the new head to an audit log under
the store lock, and reads verify the chain against that anchor (tail truncation).
Rewriting both local files consistently stays possible until the governance GCS
move (same known limit as the trial registry, DECISIONS.md).

Statuses: PASS, FAIL, CANNOT_EVALUATE. Only a record whose every gate passed, in
sample and on the holdout, has ``harness_passed`` true. Passing starts the paper
shadow clock (``shadow_start``); it does not enable PAPER_AUTO, which also needs a
``paper_auto_enabled`` entry for the same spec hash.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from datetime import date
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, model_validator

from kestrel_core.audit import AuditLog
from kestrel_core.clock import Clock, SystemClock
from kestrel_core.domain_types import UtcDatetime
from kestrel_core.market_calendar import MarketCalendar
from kestrel_validation.chain_store import AppendOnlyAnchor, HeadAnchor, ObjectChainStore
from kestrel_validation.local_audit import JsonlAuditLog
from kestrel_validation.stores import StoreConfig, gcs_audit, gcs_objects, load_store_config, memo

__all__ = [
    "GATES_DIR",
    "GATES_PATH",
    "EvaluationBody",
    "GateConfig",
    "GateEntry",
    "GateIntegrityError",
    "GateRefusedError",
    "GateResult",
    "GateStatus",
    "GateStore",
    "HoldoutResult",
    "InMemoryGateLedger",
    "JsonlGateLedger",
    "PaperAutoBody",
    "RevocationBody",
    "Status",
    "StrategyGateView",
    "gate_status",
    "load_gate_config",
]

_REPO: Final = Path(__file__).resolve().parents[4]
# Governance-owned locations; tests point them at temp paths.
GATES_DIR: Path = _REPO / "data" / "gates"
GATES_PATH: Path = _REPO / "config" / "governance" / "gates.json"
GENESIS: Final = "0" * 64
_FROZEN: Final = ConfigDict(frozen=True, extra="forbid")
_HASH = r"^[0-9a-f]{64}$"


class GateIntegrityError(RuntimeError):
    """The gate ledger does not verify (edited, reordered or truncated)."""


class GateRefusedError(ValueError):
    """Governance refused the request (no candidate, bad approval, already passed)."""


class Status(StrEnum):
    PASS = "PASS"  # noqa: S105 - a status label, not a password
    FAIL = "FAIL"
    CANNOT_EVALUATE = "CANNOT_EVALUATE"


# Review finding: a PASS must carry every gate, so a gate dropped by a refactor
# cannot leave a valid PASS behind.
IN_SAMPLE_GATES: Final = frozenset({
    "cost_model_approved", "inputs_verified", "dsr", "pbo", "cost_stress",
    "independent_trades", "monte_carlo_drawdown", "years", "random_entry_nulls",
    "null_drop_rate", "perturbation", "regimes", "correlation",
})  # fmt: skip
HOLDOUT_GATES: Final = frozenset(
    {"holdout_trades", "holdout_cost_stress", "holdout_sharpe", "holdout_drawdown"}
)


def holdout_status(gates: Sequence[GateResult]) -> Status:
    """Owner: fewer than the minimum holdout trades is CANNOT_EVALUATE, whatever
    the other holdout gates say. Otherwise the usual combination."""
    if any(g.name == "holdout_trades" and g.status is Status.CANNOT_EVALUATE for g in gates):
        return Status.CANNOT_EVALUATE
    return combine([g.status for g in gates])


def combine(statuses: Sequence[Status]) -> Status:
    """FAIL if any gate failed, else CANNOT_EVALUATE if any could not be judged,
    else PASS. An empty list is CANNOT_EVALUATE (nothing was checked)."""
    if not statuses:
        return Status.CANNOT_EVALUATE
    if Status.FAIL in statuses:
        return Status.FAIL
    if Status.CANNOT_EVALUATE in statuses:
        return Status.CANNOT_EVALUATE
    return Status.PASS


# ---------------------------------------------------------------- config
class GateConfig(BaseModel):
    """Owner-set thresholds (config/governance/gates.json). Every field is
    required: there are no defaults, so a missing key fails validation and every
    gate is then CANNOT_EVALUATE."""

    model_config = _FROZEN

    dsr_min: float = Field(gt=0, lt=1)
    pbo_max: float = Field(gt=0, lt=1)
    pbo_blocks: int = Field(strict=True, ge=2, le=20)
    pbo_min_variants: int = Field(strict=True, ge=2)
    pbo_min_proposed: int = Field(strict=True, ge=1)
    cost_stress: Literal[2, 3]
    min_independent_trades: int = Field(strict=True, ge=1)
    min_corr_sessions: int = Field(strict=True, ge=2)
    mc_max_drawdown: float = Field(gt=0, lt=1)
    mc_block_sizes: tuple[int, ...] = Field(min_length=1)
    mc_min_paths: int = Field(strict=True, ge=10)
    min_full_years: int = Field(strict=True, ge=1)
    min_positive_year_share: float = Field(gt=0, le=1)
    max_best_year_share: float = Field(gt=0, le=1)
    null_p_max: float = Field(gt=0, lt=1)
    null_min_n: int = Field(strict=True, ge=1)
    null_drop_rate_max: float = Field(ge=0, lt=1)
    perturbation_cliff_max: float = Field(gt=0, le=1)
    corr_max_abs: float = Field(gt=0, le=1)
    corr_min_overlap: int = Field(strict=True, ge=2)
    holdout_min_trades: int = Field(strict=True, ge=1)
    holdout_sharpe_ratio_min: float = Field(gt=0)
    paper_auto_approval_max_days: int = Field(strict=True, ge=1, le=365)
    approved_by: str = Field(min_length=1)
    approved_on: date
    note: str = ""

    @model_validator(mode="after")
    def _check(self) -> GateConfig:
        if self.pbo_blocks % 2:
            raise ValueError("pbo_blocks must be even")
        if self.pbo_min_proposed > self.pbo_min_variants:
            raise ValueError("pbo_min_proposed cannot exceed pbo_min_variants")
        if len(set(self.mc_block_sizes)) != len(self.mc_block_sizes) or any(
            b < 1 for b in self.mc_block_sizes
        ):
            raise ValueError("mc_block_sizes must be distinct positive integers")
        return self

    def sha256(self) -> str:
        return _sha(self.model_dump(mode="json"))


def load_gate_config(path: Path | None = None) -> tuple[GateConfig | None, str]:
    """(config, "") or (None, why). No file or a bad file: nothing can pass."""
    path = path or GATES_PATH
    try:
        return GateConfig.model_validate_json(path.read_text(encoding="utf-8")), ""
    except OSError:
        return None, f"no gate config at {path.name} (owner must set it)"
    except ValidationError as exc:
        return None, f"gate config {path.name} is invalid ({exc.error_count()} errors)"


# ---------------------------------------------------------------- records
class GateResult(BaseModel):
    """One gate: its verdict, the measured value, the threshold and every input
    it used (with source hashes), so a reviewer can recompute it."""

    model_config = _FROZEN

    name: str = Field(pattern=r"^[a-z0-9_]{2,64}$")
    status: Status
    value: JsonValue = None
    threshold: JsonValue = None
    inputs: dict[str, JsonValue] = Field(default_factory=dict)
    detail: str = Field(default="", max_length=500)


class HoldoutResult(BaseModel):
    model_config = _FROZEN

    status: Status
    read_seq: int | None = None  # the trial-registry holdout_read entry
    read_hash: str | None = Field(default=None, pattern=_HASH)
    first_session: date | None = None
    last_session: date | None = None
    gates: tuple[GateResult, ...] = ()
    detail: str = Field(default="", max_length=500)


class EvaluationBody(BaseModel):
    model_config = _FROZEN

    strategy_id: str = Field(min_length=1, max_length=128)
    family_id: str
    spec_hash: str = Field(pattern=_HASH)
    candidate_hash: str = Field(pattern=_HASH)
    trial_seq: int = Field(ge=1)
    trial_hash: str = Field(pattern=_HASH)
    data_hash: str
    cost_hash: str
    run_hash: str = Field(pattern=_HASH)
    # Owner (Phase 4D): the pass is bound to equity, risk buckets, leverage and
    # costs (kestrel_core.run_config.run_config_hash), not only to the spec.
    run_config_hash: str = Field(pattern=_HASH)
    trial_git_sha: str
    evaluator_git_sha: str
    registry_head: str = Field(pattern=_HASH)
    config_sha256: str | None = Field(default=None, pattern=_HASH)
    config: dict[str, JsonValue] | None = None  # None: config missing or invalid
    config_problem: str = ""
    in_sample: tuple[GateResult, ...]
    in_sample_status: Status
    holdout: HoldoutResult | None = None  # None: not reached (in-sample not all PASS)
    status: Status
    # In-sample per-session series, kept so later candidates can be correlated with
    # promoted strategies (ISO dates; finite floats).
    sessions: tuple[date, ...] = ()
    returns: tuple[float, ...] = ()

    @property
    def harness_passed(self) -> bool:
        return self.status is Status.PASS

    @model_validator(mode="after")
    def _consistent(self) -> EvaluationBody:
        if len(self.sessions) != len(self.returns):
            raise ValueError("sessions and returns differ in length")
        if not all(math.isfinite(x) for x in self.returns) or not _all_finite(
            [g.model_dump(mode="json") for g in self.in_sample]
        ):
            raise ValueError("gate record contains inf or NaN")
        if self.holdout is not None and not _all_finite(self.holdout.model_dump(mode="json")):
            raise ValueError("holdout result contains inf or NaN")
        if self.in_sample_status is not combine([g.status for g in self.in_sample]):
            raise ValueError("in_sample_status does not follow from the gates")
        want = (
            self.in_sample_status
            if self.in_sample_status is not Status.PASS
            else Status.CANNOT_EVALUATE
            if self.holdout is None
            else self.holdout.status
        )
        if self.status is not want:
            raise ValueError("overall status does not follow from the gates")
        if self.holdout is not None and self.in_sample_status is not Status.PASS:
            raise ValueError("the holdout may be read only after every in-sample gate passed")
        if (
            self.holdout is not None
            and self.holdout.gates
            and self.holdout.status is not holdout_status(self.holdout.gates)
        ):
            raise ValueError("holdout status does not follow from its gates")
        if (
            self.holdout is not None
            and not self.holdout.gates
            and self.holdout.status is (Status.PASS)
        ):
            raise ValueError("a holdout PASS needs its gates")
        if self.status is Status.PASS:
            names = {g.name for g in self.in_sample}
            hnames = {g.name for g in self.holdout.gates} if self.holdout else set()
            if names != IN_SAMPLE_GATES or hnames != HOLDOUT_GATES:
                raise ValueError("a PASS must carry every in-sample and holdout gate")
        return self


class PaperAutoBody(BaseModel):
    model_config = _FROZEN

    strategy_id: str
    spec_hash: str = Field(pattern=_HASH)
    run_config_hash: str = Field(pattern=_HASH)
    evaluation_seq: int = Field(ge=1)
    evaluation_hash: str = Field(pattern=_HASH)
    approval_id: str = Field(min_length=1)
    approved_by: str = Field(min_length=1)


class RevocationBody(BaseModel):
    model_config = _FROZEN

    strategy_id: str
    reason: str = Field(min_length=1, max_length=500)


GateKind = Literal["evaluation", "paper_auto_enabled", "revocation"]
_BODY: Final[dict[str, type[BaseModel]]] = {
    "evaluation": EvaluationBody,
    "paper_auto_enabled": PaperAutoBody,
    "revocation": RevocationBody,
}


class GateEntry(BaseModel):
    model_config = _FROZEN

    seq: int = Field(ge=1)
    timestamp: UtcDatetime
    actor: str = Field(min_length=1, max_length=128)
    kind: GateKind
    body: dict[str, JsonValue]
    prev_hash: str = Field(pattern=_HASH)
    hash: str = Field(pattern=_HASH)

    def compute_hash(self) -> str:
        return _sha(self.model_dump(mode="json", exclude={"hash"}))

    def parsed(self) -> BaseModel:
        return _BODY[self.kind].model_validate(self.body)


def _sha(obj: Any) -> str:
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode()).hexdigest()


def _all_finite(v: Any) -> bool:
    if isinstance(v, float):
        return math.isfinite(v)
    if isinstance(v, dict):
        return all(_all_finite(x) for x in v.values())
    if isinstance(v, list | tuple):
        return all(_all_finite(x) for x in v)
    return True


def _verify(entries: Sequence[GateEntry], expected_head: str | None = None) -> None:
    prev = GENESIS
    for i, e in enumerate(entries, start=1):
        if e.seq != i:
            raise GateIntegrityError(f"sequence gap at position {i}")
        if e.prev_hash != prev:
            raise GateIntegrityError(f"broken link at seq {e.seq}")
        if e.compute_hash() != e.hash:
            raise GateIntegrityError(f"content hash mismatch at seq {e.seq}")
        try:
            e.parsed()
        except ValidationError as exc:
            raise GateIntegrityError(f"body of seq {e.seq} fails its schema") from exc
        prev = e.hash
    if expected_head is not None and prev != expected_head:
        raise GateIntegrityError("gate ledger head does not match the audit-log anchor")


# ---------------------------------------------------------------- storage
Builder = Callable[[Sequence[GateEntry]], GateEntry]
OnCommit = Callable[[GateEntry], None]


class GateLedger(Protocol):
    def entries(self) -> list[GateEntry]: ...

    def append(self, build: Builder, on_commit: OnCommit) -> GateEntry: ...


class InMemoryGateLedger:
    """Tests only (static guard)."""

    def __init__(self) -> None:
        self._entries: list[GateEntry] = []
        self._lock = threading.Lock()

    def entries(self) -> list[GateEntry]:
        with self._lock:
            return list(self._entries)

    def append(self, build: Builder, on_commit: OnCommit) -> GateEntry:
        with self._lock:
            entry = build(list(self._entries))
            self._entries.append(entry)
            on_commit(entry)
            return entry


class JsonlGateLedger:
    """One JSON entry per line, appended under an exclusive lock and fsynced.
    Every read and append re-verifies the chain (fail closed)."""

    def __init__(self, path: Path) -> None:
        self._path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(exist_ok=True)

    @contextmanager
    def _locked(self, mode: str) -> Iterator[Any]:
        with self._path.open(mode, encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX if "a" in mode else fcntl.LOCK_SH)
            try:
                yield fh
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)

    def _read(self) -> list[GateEntry]:
        text = self._path.read_text(encoding="utf-8")
        if text and not text.endswith("\n"):
            raise GateIntegrityError("gate ledger ends mid-line")
        try:
            out = [GateEntry.model_validate_json(line) for line in text.splitlines()]
        except ValidationError as exc:
            raise GateIntegrityError("gate ledger has an unreadable entry") from exc
        _verify(out)
        return out

    def entries(self) -> list[GateEntry]:
        with self._locked("r"):
            return self._read()

    def append(self, build: Builder, on_commit: OnCommit) -> GateEntry:
        with self._locked("a") as fh:
            entry = build(self._read())
            fh.write(entry.model_dump_json() + "\n")
            fh.flush()
            os.fsync(fh.fileno())
            on_commit(entry)
            return entry


# ---------------------------------------------------------------- views
class GateStatus(BaseModel):
    """A strategy's current gate state, derived from the verified ledger."""

    model_config = _FROZEN

    strategy_id: str
    spec_hash: str
    run_config_hash: str
    harness_passed: bool
    paper_auto_enabled: bool  # an owner approval consumed for THIS spec + run config
    shadow_start: date | None  # exchange date of the pass; None if not passed
    evaluation_seq: int
    evaluation_hash: str
    status: Status
    revoked: bool


class StrategyGateView(Protocol):
    """What kestrel_alerts reads (structural; alerts does not import this package)."""

    strategy_id: str
    spec_hash: str
    run_config_hash: str
    harness_passed: bool
    paper_auto_enabled: bool


def _status_of(entries: Sequence[GateEntry], strategy_id: str) -> GateStatus | None:
    """Latest evaluation of ``strategy_id``; a later revocation clears its pass, and
    a paper_auto entry counts only for that evaluation's spec hash, after it."""
    last: GateEntry | None = None
    revoked = False
    enabled = False
    for e in entries:
        if e.body.get("strategy_id") != strategy_id:
            continue
        if e.kind == "evaluation":
            last, revoked, enabled = e, False, False
        elif e.kind == "revocation" and last is not None:
            revoked, enabled = True, False
        elif (
            e.kind == "paper_auto_enabled"
            and last is not None
            and not revoked
            and e.body.get("evaluation_hash") == last.hash
            and e.body.get("spec_hash") == last.body.get("spec_hash")
            and e.body.get("run_config_hash") == last.body.get("run_config_hash")
        ):
            enabled = True
    if last is None:
        return None
    ev = EvaluationBody.model_validate(last.body)
    passed = ev.harness_passed and not revoked
    return GateStatus(
        strategy_id=strategy_id, spec_hash=ev.spec_hash,
        run_config_hash=ev.run_config_hash, harness_passed=passed,
        paper_auto_enabled=passed and enabled,
        shadow_start=MarketCalendar.exchange_date(last.timestamp) if passed else None,
        evaluation_seq=last.seq, evaluation_hash=last.hash, status=ev.status, revoked=revoked,
    )  # fmt: skip


class GateStore:
    """Append + read. Built only by ``governance_gate_store`` (promotion) or tests."""

    def __init__(
        self, ledger: GateLedger, clock: Clock, audit: AuditLog, anchor: HeadAnchor | None = None
    ) -> None:
        self._ledger = ledger
        self._clock = clock
        self._audit = audit
        self._head_anchor = anchor  # 4E: governance checkpoint on GCS

    @property
    def audit_log(self) -> AuditLog:
        return self._audit

    def _anchor(self) -> str | None:
        if self._head_anchor is not None:
            return self._head_anchor.read()
        for e in reversed(self._audit.entries()):
            if e.action.startswith("gates.") and e.outcome == "recorded":
                h = e.inputs.get("hash")
                return h if isinstance(h, str) else None
        return None

    def append(
        self,
        *,
        actor: str,
        kind: GateKind,
        body: BaseModel,
        check: Callable[[Sequence[GateEntry]], None] = lambda _cur: None,
    ) -> GateEntry:
        data = body.model_dump(mode="json")
        summary: dict[str, JsonValue] = {
            k: data.get(k) for k in ("strategy_id", "spec_hash", "status", "approval_id")
        }

        def build(current: Sequence[GateEntry]) -> GateEntry:
            head = current[-1].hash if current else GENESIS
            anchor = self._anchor()
            if current and anchor is None:
                raise GateIntegrityError("gate ledger has entries but no audit-log anchor")
            if anchor is not None and anchor != head:
                raise GateIntegrityError("gate ledger head differs from the audit-log anchor")
            check(current)
            tmp = GateEntry(seq=len(current) + 1, timestamp=self._clock.now(), actor=actor,
                            kind=kind, body=data, prev_hash=head, hash=GENESIS)  # fmt: skip
            return tmp.model_copy(update={"hash": tmp.compute_hash()})

        def commit(entry: GateEntry) -> None:
            self._audit.append(actor=actor, action=f"gates.{kind}",
                               inputs={"seq": entry.seq, "hash": entry.hash, **summary},
                               outcome="recorded")  # fmt: skip
            if self._head_anchor is not None:
                self._head_anchor.write(entry.seq, entry.hash, self._clock.now())

        try:
            return self._ledger.append(build, commit)
        except GateRefusedError as exc:
            self.audit_refusal(actor=actor, action=f"gates.{kind}", inputs=summary, why=str(exc))
            raise

    def audit_refusal(
        self, *, actor: str, action: str, inputs: dict[str, JsonValue], why: str
    ) -> None:
        self._audit.append(actor=actor, action=action, inputs=inputs,
                           outcome=f"refused: {why}"[:256])  # fmt: skip

    def entries(self) -> list[GateEntry]:
        """Verified against the audit anchor on every read (fail closed)."""
        cur = self._ledger.entries()
        anchor = self._anchor()
        if cur and anchor is None:
            # Review finding: an emptied audit log must not disable the head check.
            raise GateIntegrityError("gate ledger has entries but no audit-log anchor")
        _verify(cur, anchor)
        return cur

    def status(self, strategy_id: str) -> GateStatus | None:
        return _status_of(self.entries(), strategy_id)

    def promoted(self) -> list[tuple[GateEntry, EvaluationBody]]:
        """Strategies whose latest evaluation passed and is not revoked."""
        cur = self.entries()
        out = []
        for sid in dict.fromkeys(str(e.body.get("strategy_id")) for e in cur):
            st = _status_of(cur, sid)
            if st is not None and st.harness_passed:
                e = cur[st.evaluation_seq - 1]
                out.append((e, EvaluationBody.model_validate(e.body)))
        return out


GATES_PREFIX: Final = "gates/"
GATES_HEADS: Final = "heads/gates/"  # create-only, in the governance-ledger bucket (F03)


def _gcs_ledger(cfg: StoreConfig) -> ObjectChainStore[GateEntry]:
    return ObjectChainStore(
        gcs_objects(cfg, cfg.bucket("ledger"), "governance"), prefix=GATES_PREFIX,
        model=GateEntry, verify=_verify, integrity_error=GateIntegrityError,
    )  # fmt: skip


def gate_hashes(cfg: StoreConfig) -> list[str]:
    """Read-only: the hash of every entry of the verified chain (F03 head copy)."""
    return [e.hash for e in _gcs_ledger(cfg).entries()]


def _governance_gate_store() -> GateStore:
    """THE gate store (fixed location). Called only through promotion and
    ``gate_status`` (static guard). Backend from config/governance/stores.json
    (4E): the governance bucket as the governance service account, or the local
    JSONL file (tests/offline). A missing or invalid config raises."""
    cfg = load_store_config()
    clock = SystemClock()
    if cfg.backend == "local":
        return GateStore(JsonlGateLedger(GATES_DIR / "gates.jsonl"), clock,
                         JsonlAuditLog(GATES_DIR / "audit.jsonl", clock))  # fmt: skip
    ledger = memo(("gates", cfg), lambda: _gcs_ledger(cfg))
    anchor = AppendOnlyAnchor(gcs_objects(cfg, cfg.bucket("ledger"), "governance"), GATES_HEADS)
    return GateStore(ledger, clock, gcs_audit(cfg), anchor)


def gate_status(strategy_id: str) -> GateStatus | None:
    """Read-only: the verified gate state of a strategy (None: never evaluated).
    Raises GateIntegrityError if the ledger does not verify; callers fail closed."""
    return _governance_gate_store().status(strategy_id)
