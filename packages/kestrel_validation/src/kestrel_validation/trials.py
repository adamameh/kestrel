"""Append-only trial registry (Phase 4B; CLAUDE.md "Strategy Research", rule 12).

One hash-chained ledger holds three kinds of entry:

* ``family``        a registered hypothesis family: id + hypothesis text
* ``trial``         one backtest run (any spec, any parameters, ok or error) with
                    spec hash, full spec, run config, data hash, git SHA, config
                    and cost hashes, cost multiplier and metrics
* ``holdout_read``  the single sealed-holdout read of one candidate (promotion)

The API is append + read. There is no update or delete; ``verify`` catches any
edit, reorder or mid-chain removal (tail removal needs an external head, as with
the audit log). Every append is mirrored to the audit log. Storage immutability
comes later (governance GCS bucket, before Phase 5); the local JSONL store is for
4B only.

Trial counts (used by the Deflated Sharpe): a trial is a distinct
(spec_hash, data_hash, cost_hash, run_hash). Only the cost-stress multiplier is
shared: reruns of the same spec, data, costs and run config at 1x/2x/3x are one
trial; any other change (parameters, universe, window, equity, leverage, risk
caps, cost table) is a new trial. Errors count. ``trial_count()`` with no family
is the GLOBAL count over every family, so splitting one idea into many families
cannot lower it. The registry recomputes ``spec_hash`` from the recorded spec, so
a caller cannot file many specs under one hash.

Location (review finding): research never chooses the registry. ``run_trial``,
promotion and the CLI all use ``governance_registry()``, built from the fixed
``GOVERNANCE_DIR``. ``InMemoryLedgerStore`` is for tests only (static guard).

Tail truncation: every append's resulting head hash is written to the audit log;
``verify()`` checks the ledger head against the last recorded one.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import Any, Final, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from kestrel_core.audit import AuditLog
from kestrel_core.clock import Clock, SystemClock
from kestrel_core.domain_types import UtcDatetime
from kestrel_core.strategy_spec import FamilyId, Hypothesis, StrategySpec
from kestrel_validation.local_audit import JsonlAuditLog

__all__ = [
    "GENESIS_HASH",
    "FamilyBody",
    "HoldoutReadBody",
    "InMemoryLedgerStore",
    "JsonlLedgerStore",
    "LedgerEntry",
    "LedgerIntegrityError",
    "LedgerStore",
    "RegistryRefusedError",
    "TrialBody",
    "TrialMetrics",
    "TrialRegistry",
    "candidate_hash",
    "governance_registry",
    "run_hash",
]

GENESIS_HASH: Final = "0" * 64
# Governance-owned location; tests point it at a temp dir. Moves to a governance
# GCS bucket before Phase 5 (DECISIONS.md).
GOVERNANCE_DIR: Path = Path(__file__).resolve().parents[4] / "data" / "trials"
Kind = Literal["family", "trial", "holdout_read"]
_FROZEN = ConfigDict(frozen=True, extra="forbid")


class LedgerIntegrityError(RuntimeError):
    """The stored ledger does not verify (edited, reordered or truncated mid-chain)."""


class RegistryRefusedError(ValueError):
    """The registry refused an append (unknown family, duplicate, second holdout read)."""


class TrialMetrics(BaseModel):
    model_config = _FROZEN

    n_sessions: int = Field(ge=0)
    n_trades: int = Field(ge=0)
    sharpe: float | None  # per session; None when the series is flat
    skew: float | None
    kurtosis: float | None
    total_return: float
    ending_equity: Decimal
    returns_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class FamilyBody(BaseModel):
    model_config = _FROZEN

    family_id: FamilyId
    hypothesis: Hypothesis


class TrialBody(BaseModel):
    model_config = _FROZEN

    family_id: FamilyId
    strategy_id: str
    spec_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    spec: dict[str, JsonValue]  # the full canonical spec: every parameter
    run: dict[str, JsonValue]  # window, equity, leverage, risk config
    stress: int = Field(ge=1)  # cost multiplier
    git_sha: str = Field(min_length=1)
    config_hash: str
    cost_hash: str
    data_hash: str
    status: Literal["ok", "error"]
    error: str | None = None
    metrics: TrialMetrics | None = None

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.spec_hash, self.data_hash, self.cost_hash, run_hash(self.run))


def _sha(obj: Any) -> str:
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(blob.encode()).hexdigest()


def run_hash(run: Mapping[str, Any]) -> str:
    return _sha(dict(run))


def candidate_hash(spec: StrategySpec) -> str:
    """Spec hash without ``strategy_id``: renaming a spec is not a new candidate."""
    body = spec.model_dump(mode="json")
    body.pop("strategy_id")
    return _sha(body)


class HoldoutReadBody(BaseModel):
    model_config = _FROZEN

    family_id: FamilyId
    strategy_id: str
    spec_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    candidate_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    # Owner (Phase 4B): one holdout read per FAMILY. A further read in the same
    # family needs an owner approval (approval queue id + approver), recorded here.
    approval_id: str | None = None
    approved_by: str | None = None


_BODY: Final[dict[str, type[BaseModel]]] = {
    "family": FamilyBody,
    "trial": TrialBody,
    "holdout_read": HoldoutReadBody,
}


class LedgerEntry(BaseModel):
    model_config = _FROZEN

    seq: int = Field(ge=1)
    timestamp: UtcDatetime
    actor: str = Field(min_length=1, max_length=128)
    kind: Kind
    body: dict[str, JsonValue]
    prev_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    hash: str = Field(pattern=r"^[0-9a-f]{64}$")

    def compute_hash(self) -> str:
        payload = self.model_dump(mode="json", exclude={"hash"})
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(blob.encode()).hexdigest()

    def parsed(self) -> BaseModel:
        return _BODY[self.kind].model_validate(self.body)


def _verify(entries: Sequence[LedgerEntry], expected_head: str | None = None) -> None:
    prev = GENESIS_HASH
    for i, e in enumerate(entries, start=1):
        if e.seq != i:
            raise LedgerIntegrityError(f"sequence gap at position {i}")
        if e.prev_hash != prev:
            raise LedgerIntegrityError(f"broken link at seq {e.seq}")
        if e.compute_hash() != e.hash:
            raise LedgerIntegrityError(f"content hash mismatch at seq {e.seq}")
        try:
            e.parsed()  # body must still match its schema
        except ValidationError as exc:
            raise LedgerIntegrityError(f"body of seq {e.seq} fails its schema") from exc
        prev = e.hash
    if expected_head is not None and prev != expected_head:
        raise LedgerIntegrityError("head hash does not match the externally stored head")


# Builds the next entry from the verified current entries; raises to refuse.
Builder = Callable[[Sequence[LedgerEntry]], LedgerEntry]
# Runs after the entry is durable, still under the store lock (audit anchor), so
# no other appender can see the ledger head ahead of its anchor.
OnCommit = Callable[[LedgerEntry], None]


class LedgerStore(Protocol):
    def entries(self) -> list[LedgerEntry]: ...

    def append(self, build: Builder, on_commit: OnCommit) -> LedgerEntry: ...


class InMemoryLedgerStore:
    def __init__(self) -> None:
        self._entries: list[LedgerEntry] = []
        self._lock = threading.Lock()

    def entries(self) -> list[LedgerEntry]:
        with self._lock:
            return list(self._entries)

    def append(self, build: Builder, on_commit: OnCommit) -> LedgerEntry:
        with self._lock:
            entry = build(list(self._entries))
            self._entries.append(entry)
            on_commit(entry)
            return entry


class JsonlLedgerStore:
    """One JSON entry per line, appended under an exclusive file lock and fsynced.
    Every read and append re-verifies the whole chain (fail closed)."""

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

    def _read(self) -> list[LedgerEntry]:
        text = self._path.read_text(encoding="utf-8")
        if text and not text.endswith("\n"):
            raise LedgerIntegrityError("ledger file ends mid-line")
        out = [LedgerEntry.model_validate_json(line) for line in text.splitlines()]
        _verify(out)
        return out

    def entries(self) -> list[LedgerEntry]:
        with self._locked("r"):
            return self._read()

    def append(self, build: Builder, on_commit: OnCommit) -> LedgerEntry:
        with self._locked("a") as fh:
            entry = build(self._read())
            fh.write(entry.model_dump_json() + "\n")
            fh.flush()
            os.fsync(fh.fileno())
            on_commit(entry)
            return entry


class TrialRegistry:
    """Append + read only. Research may record families and trials; only
    ``kestrel_validation.promotion`` may call ``record_holdout_read`` (static guard)."""

    def __init__(self, store: LedgerStore, clock: Clock, audit: AuditLog) -> None:
        self._store = store
        self._clock = clock
        self._audit = audit

    @property
    def audit_log(self) -> AuditLog:
        return self._audit

    def _anchor(self) -> str | None:
        """Last ledger head the audit log recorded (None if nothing appended yet)."""
        for e in reversed(self._audit.entries()):
            if e.action.startswith("trial_registry.") and e.outcome == "recorded":
                h = e.inputs.get("hash")
                return h if isinstance(h, str) else None
        return None

    # ------------------------------------------------------------ appends
    def _append(
        self,
        actor: str,
        kind: Kind,
        body: BaseModel,
        check: Callable[[Sequence[LedgerEntry]], None],
    ) -> LedgerEntry:
        data = body.model_dump(mode="json")

        def build(current: Sequence[LedgerEntry]) -> LedgerEntry:
            anchor = self._anchor()
            head = current[-1].hash if current else GENESIS_HASH
            if anchor is not None and anchor != head:
                raise LedgerIntegrityError("ledger head differs from the audit-log anchor")
            check(current)
            tmp = LedgerEntry(
                seq=len(current) + 1,
                timestamp=self._clock.now(),
                actor=actor,
                kind=kind,
                body=data,
                prev_hash=current[-1].hash if current else GENESIS_HASH,
                hash=GENESIS_HASH,
            )
            return tmp.model_copy(update={"hash": tmp.compute_hash()})

        def commit(entry: LedgerEntry) -> None:
            # If this fails the ledger is ahead of its anchor: every later append
            # and verify fails closed until a human looks (RUNBOOK).
            self._audit.append(
                actor=actor, action=f"trial_registry.{kind}",
                inputs={"seq": entry.seq, "hash": entry.hash, **_summary(kind, data)},
                outcome="recorded",
            )  # fmt: skip

        try:
            entry = self._store.append(build, commit)
        except RegistryRefusedError as exc:
            self._audit.append(
                actor=actor, action=f"trial_registry.{kind}",
                inputs=_summary(kind, data), outcome=f"refused: {exc}"[:256],
            )  # fmt: skip
            raise
        return entry

    def register_family(self, *, actor: str, family_id: str, hypothesis: Hypothesis) -> LedgerEntry:
        body = FamilyBody(family_id=family_id, hypothesis=hypothesis)

        def check(cur: Sequence[LedgerEntry]) -> None:
            if _family(cur, family_id) is not None:
                raise RegistryRefusedError(f"family {family_id} is already registered")

        return self._append(actor, "family", body, check)

    def record_trial(self, *, actor: str, body: TrialBody) -> LedgerEntry:
        def check(cur: Sequence[LedgerEntry]) -> None:
            fam = _family(cur, body.family_id)
            if fam is None:
                raise RegistryRefusedError(f"family {body.family_id} is not registered")
            if body.spec.get("family_id") != body.family_id:
                raise RegistryRefusedError("spec family_id does not match the trial's family")
            if body.spec.get("hypothesis") != fam.hypothesis.model_dump(mode="json"):
                raise RegistryRefusedError("spec hypothesis differs from the registered family")
            try:
                real = StrategySpec.model_validate(body.spec).spec_hash()
            except ValidationError as exc:
                raise RegistryRefusedError("recorded spec is not a valid StrategySpec") from exc
            if real != body.spec_hash:
                raise RegistryRefusedError("spec_hash does not match the recorded spec")

        return self._append(actor, "trial", body, check)

    def record_holdout_read(self, *, actor: str, body: HoldoutReadBody) -> LedgerEntry:
        """PROMOTION ONLY. Refuses a second read of the same candidate (keyed on the
        spec without its strategy_id) and a candidate with no ok trial of this exact
        spec. Atomic with the append, under the store lock."""

        def check(cur: Sequence[LedgerEntry]) -> None:
            if _family(cur, body.family_id) is None:
                raise RegistryRefusedError(f"family {body.family_id} is not registered")
            if any(
                e.kind == "holdout_read" and e.body.get("candidate_hash") == body.candidate_hash
                for e in cur
            ):
                raise RegistryRefusedError("this candidate has already read the holdout")
            family_read = any(
                e.kind == "holdout_read" and e.body.get("family_id") == body.family_id for e in cur
            )
            if family_read and (body.approval_id is None or body.approved_by is None):
                raise RegistryRefusedError(
                    f"family {body.family_id} already used its holdout read; "
                    "a further read needs owner approval"
                )
            if body.approval_id is not None and any(
                e.kind == "holdout_read" and e.body.get("approval_id") == body.approval_id
                for e in cur
            ):
                raise RegistryRefusedError("this approval was already used for a holdout read")
            if not any(
                e.kind == "trial"
                and e.body.get("spec_hash") == body.spec_hash
                and e.body.get("status") == "ok"
                for e in cur
            ):
                raise RegistryRefusedError("candidate has no recorded ok trial")

        return self._append(actor, "holdout_read", body, check)

    def audit_refusal(
        self, *, actor: str, action: str, inputs: Mapping[str, JsonValue], why: str
    ) -> None:
        """Audit a refusal that happened before any ledger append (e.g. sealed bars)."""
        self._audit.append(actor=actor, action=action, inputs=inputs,
                           outcome=f"refused: {why}"[:256])  # fmt: skip

    # ------------------------------------------------------------ reads
    def entries(self) -> list[LedgerEntry]:
        return self._store.entries()

    def head_hash(self) -> str:
        cur = self._store.entries()
        return cur[-1].hash if cur else GENESIS_HASH

    def verify(self, expected_head: str | None = None) -> None:
        """Verify the chain against ``expected_head`` or, by default, the head last
        recorded in the audit log (catches tail truncation)."""
        _verify(self._store.entries(), expected_head or self._anchor())

    def family(self, family_id: str) -> FamilyBody | None:
        return _family(self._store.entries(), family_id)

    def trials(self, family_id: str | None = None) -> list[TrialBody]:
        out = []
        for e in self._store.entries():
            if e.kind == "trial":
                t = TrialBody.model_validate(e.body)
                if family_id is None or t.family_id == family_id:
                    out.append(t)
        return out

    def trial_count(self, family_id: str | None = None) -> int:
        """Distinct trials in the family, or globally. Every holdout read also counts
        as one trial (owner, Phase 4B): looking at the holdout is a selection step."""
        reads = sum(
            e.kind == "holdout_read" and (family_id is None or e.body.get("family_id") == family_id)
            for e in self._store.entries()
        )
        return len({t.key for t in self.trials(family_id)}) + reads

    def trial_sharpes(self, family_id: str | None = None) -> list[float]:
        """One Sharpe per distinct trial: the lowest-stress ok run that has one."""
        best: dict[tuple[str, str, str, str], tuple[int, float]] = {}
        for t in self.trials(family_id):
            if t.status != "ok" or t.metrics is None or t.metrics.sharpe is None:
                continue
            if t.key not in best or t.stress < best[t.key][0]:
                best[t.key] = (t.stress, t.metrics.sharpe)
        return [sr for _, sr in best.values()]

    def holdout_reads(self, candidate: str) -> int:
        """Holdout reads of a candidate (``candidate_hash``)."""
        return sum(
            e.kind == "holdout_read" and e.body.get("candidate_hash") == candidate
            for e in self._store.entries()
        )


def governance_registry() -> TrialRegistry:
    """THE trial registry: the only one run_trial, promotion and the CLI use."""
    clock = SystemClock()
    return TrialRegistry(
        JsonlLedgerStore(GOVERNANCE_DIR / "ledger.jsonl"),
        clock,
        JsonlAuditLog(GOVERNANCE_DIR / "audit.jsonl", clock),
    )


def _family(entries: Sequence[LedgerEntry], family_id: str) -> FamilyBody | None:
    for e in entries:
        if e.kind == "family" and e.body.get("family_id") == family_id:
            return FamilyBody.model_validate(e.body)
    return None


def _summary(kind: str, data: Mapping[str, Any]) -> dict[str, JsonValue]:
    keys = {
        "family": ("family_id",),
        "trial": ("family_id", "strategy_id", "spec_hash", "data_hash", "stress", "status"),
        "holdout_read": (
            "family_id",
            "strategy_id",
            "spec_hash",
            "candidate_hash",
            "approval_id",
            "approved_by",
        ),
    }[kind]
    return {k: data.get(k) for k in keys}
