"""Append-only trial registry (Phase 4B; CLAUDE.md "Strategy Research", rule 12).

One hash-chained ledger holds four kinds of entry:

* ``family``        a registered hypothesis family: id + hypothesis text
* ``trial``         one backtest run (any spec, any parameters, ok or error) with
                    spec hash, full spec, run config, data hash, git SHA, config
                    and cost hashes, cost multiplier and metrics
* ``holdout_read``  the single sealed-holdout read of one candidate (promotion)
* ``robustness``    one Phase 4C robustness run (cost stress, block bootstrap,
                    random-entry nulls, perturbation sweep, regime slices) tied to
                    an ok trial of the candidate. NOT a trial: it does not count
                    toward DSR or the weekly cap. Perturbed variants are recorded
                    as ordinary trials through ``run_trial`` and do count.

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

Weekly trial cap (Phase 4C, owner): ``config/governance/trial_cap.json`` sets a
global and a per-family limit on NEW trials (distinct keys) per ISO week in UTC.
Repeat runs of a key already in the ledger (for example cost stress at 2x/3x) do not
use the cap; errors and holdout reads do. There is no default: when the file is
missing or invalid, every new trial is refused. ``record_trial`` enforces the cap
under the store lock; ``run_trial`` checks it before the backtest as well.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Final, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, model_validator

from kestrel_core.audit import AuditLog
from kestrel_core.clock import Clock, SystemClock
from kestrel_core.domain_types import UtcDatetime
from kestrel_core.strategy_spec import FamilyId, Hypothesis, StrategySpec
from kestrel_validation.chain_store import AppendOnlyAnchor, HeadAnchor, ObjectChainStore
from kestrel_validation.local_audit import JsonlAuditLog
from kestrel_validation.stores import (
    StoreConfig,
    gcs_audit,
    gcs_objects,
    load_store_config,
    memo,
)

__all__ = [
    "GENESIS_HASH",
    "DependencyMissing",
    "FamilyBody",
    "HoldoutReadBody",
    "InMemoryLedgerStore",
    "JsonlLedgerStore",
    "LedgerEntry",
    "LedgerIntegrityError",
    "LedgerStore",
    "RegistryRefusedError",
    "RobustnessBody",
    "TrialBody",
    "TrialCap",
    "TrialMetrics",
    "TrialRegistry",
    "WeeklyUsage",
    "candidate_hash",
    "governance_registry",
    "load_trial_cap",
    "run_hash",
]

GENESIS_HASH: Final = "0" * 64
# Local (tests/offline) location; tests point it at a temp dir. The real registry
# is in the governance GCS bucket (4E, config/governance/stores.json).
GOVERNANCE_DIR: Path = Path(__file__).resolve().parents[4] / "data" / "trials"
# Owner-set weekly trial cap (Phase 4C). Tests point it at a temp file.
CAP_PATH: Path = Path(__file__).resolve().parents[4] / "config" / "governance" / "trial_cap.json"
Kind = Literal["family", "trial", "holdout_read", "robustness"]
RobustnessTest = Literal["cost_stress", "bootstrap", "null", "perturbation", "regimes"]
TrialKey = tuple[str, str, str, str]
_FROZEN = ConfigDict(frozen=True, extra="forbid")


class LedgerIntegrityError(RuntimeError):
    """The stored ledger does not verify (edited, reordered or truncated mid-chain)."""


class RegistryRefusedError(ValueError):
    """The registry refused an append (unknown family, duplicate, second holdout read)."""


class DependencyMissing(RegistryRefusedError):  # noqa: N818 - a state, not a failure
    """Something this append depends on is not recorded YET (e.g. the family of a
    trial). Still a refusal for direct callers; the governance drain treats it as
    not-yet-decided and retries (4E)."""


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
    # Phase 4D (owner): a perturbation variant names its parent's spec hash. The
    # registry verifies the claim (the spec must be one of perturbations(parent))
    # and DSR then counts the parent and its variants as ONE cluster.
    perturbation_of: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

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


class RobustnessBody(BaseModel):
    """One robustness run of a candidate, keyed on the candidate's trial key."""

    model_config = _FROZEN

    family_id: FamilyId
    strategy_id: str
    spec_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    data_hash: str
    cost_hash: str
    run_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    test: RobustnessTest
    params: dict[str, JsonValue]  # seed, counts, block sizes, ... (reproducible)
    status: Literal["ok", "error"]
    error: str | None = None
    summary: dict[str, JsonValue] = Field(default_factory=dict)
    result_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @property
    def trial_key(self) -> TrialKey:
        return (self.spec_hash, self.data_hash, self.cost_hash, self.run_hash)

    @model_validator(mode="after")
    def _finite(self) -> RobustnessBody:
        # Review finding: inf/NaN would hash as "Infinity" but store as null, so
        # the chain would fail verification. Producers map them to None first.
        if not _all_finite(self.params) or not _all_finite(self.summary):
            raise ValueError("robustness params/summary contain inf or NaN")
        return self


def _all_finite(v: Any) -> bool:
    if isinstance(v, float):
        return math.isfinite(v)
    if isinstance(v, dict):
        return all(_all_finite(x) for x in v.values())
    if isinstance(v, list | tuple):
        return all(_all_finite(x) for x in v)
    return True


class TrialCap(BaseModel):
    """Owner-set weekly limit on NEW trials (config/governance/trial_cap.json)."""

    model_config = _FROZEN

    weekly_global: int = Field(ge=1, le=100_000)
    weekly_per_family: int = Field(ge=1, le=100_000)
    approved_by: str = Field(min_length=1)
    set_on: date
    note: str = ""


def load_trial_cap(path: Path | None = None) -> tuple[TrialCap | None, str]:
    """(cap, "") or (None, why). No file or a bad file means no cap: no runs."""
    path = path or CAP_PATH
    try:
        return TrialCap.model_validate_json(path.read_text(encoding="utf-8")), ""
    except OSError:
        return None, f"no weekly trial cap configured at {path.name} (owner must set it)"
    except ValidationError as exc:
        return None, f"weekly trial cap file {path.name} is invalid ({exc.error_count()} errors)"


@dataclass(frozen=True)
class WeeklyUsage:
    week: tuple[int, int]  # ISO (year, week), UTC
    global_used: int
    family_used: int
    global_cap: int | None  # None: no cap configured, so nothing may run
    family_cap: int | None

    def remaining(self) -> int:
        if self.global_cap is None or self.family_cap is None:
            return 0
        return max(0, min(self.global_cap - self.global_used, self.family_cap - self.family_used))


def _week(ts: datetime) -> tuple[int, int]:
    iso = ts.isocalendar()
    return (iso.year, iso.week)


def _trial_key(body: Mapping[str, Any]) -> TrialKey:
    run = body.get("run")
    return (
        str(body.get("spec_hash")),
        str(body.get("data_hash")),
        str(body.get("cost_hash")),
        run_hash(run if isinstance(run, Mapping) else {}),
    )


def _usage(
    entries: Sequence[LedgerEntry], family_id: str, week: tuple[int, int]
) -> tuple[set[TrialKey], int, int]:
    """(every trial key ever recorded, new trials this week globally, in the family).
    A key counts in the week of its FIRST record; holdout reads count in theirs."""
    seen: set[TrialKey] = set()
    glob = fam = 0
    for e in entries:
        if e.kind == "trial":
            k = _trial_key(e.body)
            if k in seen:
                continue
            seen.add(k)
        elif e.kind != "holdout_read":
            continue
        if _week(e.timestamp) == week:
            glob += 1
            fam += e.body.get("family_id") == family_id
    return seen, glob, fam


_BODY: Final[dict[str, type[BaseModel]]] = {
    "family": FamilyBody,
    "trial": TrialBody,
    "holdout_read": HoldoutReadBody,
    "robustness": RobustnessBody,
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

    def __init__(  # noqa: PLR0913 - the anchor is keyword-only
        self,
        store: LedgerStore,
        clock: Clock,
        audit: AuditLog,
        cap: TrialCap | None = None,
        cap_problem: str = "no weekly trial cap configured (owner must set it)",
        *,
        anchor: HeadAnchor | None = None,
    ) -> None:
        self._store = store
        self._clock = clock
        self._audit = audit
        self._cap = cap
        self._cap_problem = cap_problem
        # 4E: on GCS the head is anchored in a governance-only checkpoint object
        # (every append is still mirrored to the audit log).
        self._head_anchor = anchor

    @property
    def audit_log(self) -> AuditLog:
        return self._audit

    def _anchor(self) -> str | None:
        """Last ledger head the audit log recorded (None if nothing appended yet),
        or the governance checkpoint when one is configured."""
        if self._head_anchor is not None:
            return self._head_anchor.read()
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
            if anchor is None and current and self._head_anchor is not None:
                raise LedgerIntegrityError("ledger has entries but no head checkpoint")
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
            if self._head_anchor is not None:
                self._head_anchor.write(entry.seq, entry.hash, self._clock.now())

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
                raise DependencyMissing(f"family {body.family_id} is not registered")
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
            if body.perturbation_of is not None:
                _check_parent(cur, body)
            why = self._cap_refusal(cur, body.family_id, [body.key])
            if why is not None:
                raise RegistryRefusedError(why)

        return self._append(actor, "trial", body, check)

    def _cap_refusal(
        self, cur: Sequence[LedgerEntry], family_id: str, keys: Sequence[TrialKey]
    ) -> str | None:
        seen, glob, fam = _usage(cur, family_id, _week(self._clock.now()))
        new = len(set(keys) - seen)
        if new == 0:
            return None  # repeat runs of recorded keys (e.g. cost stress) are free
        if self._cap is None:
            return self._cap_problem
        if glob + new > self._cap.weekly_global:
            return (f"weekly trial cap reached: global {glob}/{self._cap.weekly_global} used, "
                    f"{new} new requested")  # fmt: skip
        if fam + new > self._cap.weekly_per_family:
            return (f"weekly trial cap reached: family {family_id} "
                    f"{fam}/{self._cap.weekly_per_family} used, {new} new requested")  # fmt: skip
        return None

    def cap_refusal(self, family_id: str, keys: Sequence[TrialKey]) -> str | None:
        """Why recording trials with ``keys`` now would exceed the weekly cap (None:
        it fits). Advisory pre-check for ``run_trial`` and perturbation sweeps;
        ``record_trial`` enforces it again under the store lock."""
        return self._cap_refusal(self._store.entries(), family_id, keys)

    def weekly_usage(self, family_id: str) -> WeeklyUsage:
        week = _week(self._clock.now())
        _, glob, fam = _usage(self._store.entries(), family_id, week)
        cap = self._cap
        return WeeklyUsage(
            week=week, global_used=glob, family_used=fam,
            global_cap=None if cap is None else cap.weekly_global,
            family_cap=None if cap is None else cap.weekly_per_family,
        )  # fmt: skip

    def record_robustness(self, *, actor: str, body: RobustnessBody) -> LedgerEntry:
        """A robustness run of a candidate that has an ok trial with the same key.
        Not a trial: it does not count toward DSR or the weekly cap."""

        def check(cur: Sequence[LedgerEntry]) -> None:
            if _family(cur, body.family_id) is None:
                raise DependencyMissing(f"family {body.family_id} is not registered")
            if not any(
                e.kind == "trial"
                and e.body.get("status") == "ok"
                and e.body.get("family_id") == body.family_id
                and _trial_key(e.body) == body.trial_key
                for e in cur
            ):
                raise RegistryRefusedError("robustness run has no ok trial of the candidate")
            if body.status == "ok" and _robustness_ok(cur, body.trial_key, body.test):
                # Review finding: seeds are the caller's, so reruns would allow seed
                # shopping. One ok run per (candidate trial, test); errors may retry.
                raise RegistryRefusedError(
                    f"candidate already has an ok {body.test} run (one per candidate)"
                )

        return self._append(actor, "robustness", body, check)

    def robustness_done(self, key: TrialKey, test: str) -> bool:
        """True when the candidate trial ``key`` already has an ok ``test`` run."""
        return _robustness_ok(self._store.entries(), key, test)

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
        cur = self._store.entries()
        anchor = expected_head or self._anchor()
        if cur and anchor is None and self._head_anchor is not None:
            raise LedgerIntegrityError("ledger has entries but no head checkpoint")
        _verify(cur, anchor)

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
        """Independent trials (DSR N) in the family, or globally: distinct CLUSTERS
        (Phase 4D, owner: a proposed spec and its verified perturbation variants
        are one cluster; independently proposed specs stay separate). Every holdout
        read also counts as one (owner, Phase 4B). The weekly cap still counts
        every distinct key, variants included (``weekly_usage``)."""
        reads = sum(
            e.kind == "holdout_read" and (family_id is None or e.body.get("family_id") == family_id)
            for e in self._store.entries()
        )
        return len(set(_clusters(self.trials(family_id)).values())) + reads

    def key_count(self, family_id: str | None = None) -> int:
        """Distinct trial keys, variants counted one by one (the cap's unit)."""
        return len({t.key for t in self.trials(family_id)})

    def trial_sharpes(self, family_id: str | None = None) -> list[float]:
        """One Sharpe per cluster: the proposed spec's (its lowest-stress ok run);
        if the cluster has no ok proposed run, the best of its variants."""
        trials = self.trials(family_id)
        clusters = _clusters(trials)
        best: dict[TrialKey, tuple[int, float]] = {}
        for t in trials:
            if t.status != "ok" or t.metrics is None or t.metrics.sharpe is None:
                continue
            if t.key not in best or t.stress < best[t.key][0]:
                best[t.key] = (t.stress, t.metrics.sharpe)
        out: dict[TrialKey, float] = {}
        variant_best: dict[TrialKey, float] = {}
        for k, (_, sr) in best.items():
            c = clusters[k]
            if c == k:
                out[c] = sr
            else:
                variant_best[c] = max(sr, variant_best.get(c, sr))
        for c, sr in variant_best.items():
            out.setdefault(c, sr)
        return list(out.values())

    def robustness_runs(self, family_id: str | None = None) -> list[RobustnessBody]:
        out = []
        for e in self._store.entries():
            if e.kind == "robustness":
                r = RobustnessBody.model_validate(e.body)
                if family_id is None or r.family_id == family_id:
                    out.append(r)
        return out

    def holdout_reads(self, candidate: str) -> int:
        """Holdout reads of a candidate (``candidate_hash``)."""
        return sum(
            e.kind == "holdout_read" and e.body.get("candidate_hash") == candidate
            for e in self._store.entries()
        )


TRIALS_PREFIX: Final = "trials/"
TRIALS_HEADS: Final = "heads/trials/"  # create-only, in the governance-ledger bucket (F03)


def governance_registry() -> TrialRegistry:
    """THE trial registry: the only one run_trial, promotion and the CLI use.

    Backend from config/governance/stores.json (4E): ``gcs`` is the governance
    bucket, written as the governance service account; ``local`` is the JSONL
    file (tests/offline). A missing or invalid config raises (fail closed)."""
    cfg = load_store_config()
    clock = SystemClock()
    cap, problem = load_trial_cap()
    if cfg.backend == "local":
        return TrialRegistry(
            JsonlLedgerStore(GOVERNANCE_DIR / "ledger.jsonl"),
            clock,
            JsonlAuditLog(GOVERNANCE_DIR / "audit.jsonl", clock),
            cap,
            problem,
        )
    store = memo(("trials", cfg), lambda: _gcs_store(cfg))
    anchor = AppendOnlyAnchor(gcs_objects(cfg, cfg.bucket("ledger"), "governance"), TRIALS_HEADS)
    return TrialRegistry(store, clock, gcs_audit(cfg), cap, problem, anchor=anchor)


def _gcs_store(cfg: StoreConfig) -> ObjectChainStore[LedgerEntry]:
    return ObjectChainStore(
        gcs_objects(cfg, cfg.bucket("ledger"), "governance"), prefix=TRIALS_PREFIX,
        model=LedgerEntry, verify=_verify, integrity_error=LedgerIntegrityError,
    )  # fmt: skip


def trial_hashes(cfg: StoreConfig) -> list[str]:
    """Read-only: the hash of every entry of the verified chain (F03 head copy)."""
    return [e.hash for e in _gcs_store(cfg).entries()]


def _clusters(trials: Sequence[TrialBody]) -> dict[TrialKey, TrialKey]:
    """Trial key -> cluster key. A key is a variant only if EVERY record of it
    names the same parent (an independent proposal of the same spec stays its own
    cluster); its cluster is the parent spec on the same data, costs and run."""
    parents: dict[TrialKey, set[str | None]] = {}
    for t in trials:
        parents.setdefault(t.key, set()).add(t.perturbation_of)
    out: dict[TrialKey, TrialKey] = {}
    for k, ps in parents.items():
        (p,) = ps if len(ps) == 1 else (None,)
        out[k] = k if p is None else (p, k[1], k[2], k[3])
    return out


def _check_parent(cur: Sequence[LedgerEntry], body: TrialBody) -> None:
    """A claimed parent must be an ok, non-variant trial of the same family on the
    same data, costs and run, and the spec must be one of its perturbations."""
    from kestrel_validation.perturb import perturbations  # noqa: PLC0415 - no cycle

    parent = next(
        (TrialBody.model_validate(e.body) for e in cur
         if e.kind == "trial" and e.body.get("spec_hash") == body.perturbation_of
         and e.body.get("status") == "ok" and e.body.get("perturbation_of") is None
         and e.body.get("family_id") == body.family_id
         and _trial_key(e.body)[1:] == body.key[1:]),
        None,
    )  # fmt: skip
    if parent is None:
        raise RegistryRefusedError("claimed parent is not an ok proposed trial on the same run")
    if any(e.kind == "trial" and _trial_key(e.body) == parent.key
           and e.body.get("perturbation_of") is not None for e in cur):  # fmt: skip
        # Reviewer (4D): no chains. A spec that was ever a variant cannot become a
        # parent, so hill-climbing by re-proposing the best neighbour gains nothing.
        raise RegistryRefusedError("claimed parent was itself recorded as a perturbation variant")
    spec = StrategySpec.model_validate(parent.spec)
    hashes = {v.spec.spec_hash() for v in perturbations(spec) if v.spec is not None}
    if body.spec_hash not in hashes:
        raise RegistryRefusedError("spec is not a perturbation of the claimed parent")


def _robustness_ok(entries: Sequence[LedgerEntry], key: TrialKey, test: str) -> bool:
    return any(
        e.kind == "robustness"
        and e.body.get("test") == test
        and e.body.get("status") == "ok"
        and RobustnessBody.model_validate(e.body).trial_key == key
        for e in entries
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
        "robustness": ("family_id", "strategy_id", "spec_hash", "test", "status"),
    }[kind]
    return {k: data.get(k) for k in keys}
