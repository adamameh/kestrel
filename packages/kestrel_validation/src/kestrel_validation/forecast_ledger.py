"""Forecast ledger (Phase 5A.2): governance-owned, append-only, hash-chained.

Entries: ``ladder`` (every ladder run, failures included), ``version`` (a frozen
forecaster), ``batch`` (one version's forecasts for one session), ``resolution``
(what happened). Same object chain and head checkpoint as the trial registry.

A batch is accepted only if, on GOVERNANCE's clock and calendar:
* it is in the ledger no later than close + lock (60 min, early closes included);
* its data cutoff equals the regular-session close and it targets the next session;
* its inputs_hash equals the hash of the inputs governance rebuilds itself;
* its version is registered, and this session has no batch from that version yet.

A version is accepted only if its parameters were fitted on pre-holdout data alone
and its model is a reference or survived a recorded ladder step. Every accepted
(version, target) pair counts in the multiple-testing correction, for good.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import time
from collections.abc import Callable, Collection, Sequence
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializerFunctionWrapHandler,
    ValidationError,
    model_serializer,
    model_validator,
)

from kestrel_core.audit import GENESIS_HASH, AuditLog
from kestrel_core.clock import Clock
from kestrel_core.domain_types import UtcDatetime
from kestrel_core.errors import CalendarDataError
from kestrel_core.market_calendar import MarketCalendar, Session
from kestrel_lake.holdout import load_policy
from kestrel_models.base import DailySeries, FitError
from kestrel_models.forecaster import FrozenForecaster, Target
from kestrel_validation.chain_store import HeadAnchor, ObjectChainStore, Objects
from kestrel_validation.forecast_limits import LIMITS

__all__ = [
    "REFERENCES",
    "AlphaPlan",
    "Batch",
    "CheckpointRun",
    "CheckpointTest",
    "Exclusion",
    "ExclusionRequest",
    "FileObjects",
    "ForecastEntry",
    "ForecastIntegrityError",
    "ForecastLedger",
    "ForecastRefused",
    "LadderRun",
    "Missed",
    "MissedReason",
    "Outcome",
    "Resolution",
    "Void",
    "forecast_store",
    "load_alpha_plan",
    "load_exclusions",
    "session_after",
]

PREFIX: Final = "forecasts/"
HEAD_WAITS_S: tuple[float, ...] = (0.5, 1.0, 2.0)
CHECKPOINT: Final = "ledgers/forecasts-head.json"
ALPHA_PATH: Path = (
    Path(__file__).resolve().parents[4] / "config" / "governance" / "forecast_alpha.json"
)
EXCLUSIONS_PATH: Path = ALPHA_PATH.with_name("forecast_exclusions.json")
# Always allowed in (owner): forecaster id -> its model. They count as trials too.
REFERENCES: Final = {
    "coin_flip": "coin_flip", "base_rate": "base_rate",
    "rolling_std": "rolling_std", "h001_band": "rolling_std",
}  # fmt: skip
_FROZEN = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)
_HEX = r"^[0-9a-f]{64}$"


class ForecastIntegrityError(RuntimeError):
    """The chain is broken or disagrees with its checkpoint. Nothing may be appended."""


class ForecastRefused(ValueError):  # noqa: N818 - a decision, not a failure
    """The entry breaks a rule. Final, audited."""


# ------------------------------------------------------------------ config
class Checkpoint(BaseModel):
    model_config = _FROZEN
    days: int = Field(ge=30)
    alpha: float = Field(gt=0, lt=1)


class AlphaPlan(BaseModel):
    model_config = _FROZEN
    checkpoints: tuple[Checkpoint, ...] = Field(min_length=1)
    lock_minutes: int = Field(ge=1, le=60)
    approved_by: str = Field(min_length=1)
    approved_on: date
    # Versions a NEW owner-approved plan lets in after forecasting has started.
    added_versions: tuple[str, ...] = ()
    note: str

    @model_validator(mode="after")
    def _check(self) -> Self:
        days = [c.days for c in self.checkpoints]
        if days != sorted(set(days)):
            raise ValueError("checkpoints must increase")
        if sum(c.alpha for c in self.checkpoints) > 0.05 + 1e-12:
            raise ValueError("total alpha exceeds 0.05")
        return self


def load_alpha_plan(path: Path | None = None) -> AlphaPlan:
    """No default: a missing or invalid plan raises (never proven, nothing accepted)."""
    path = path or ALPHA_PATH
    try:
        return AlphaPlan.model_validate_json(path.read_text())
    except (OSError, ValidationError) as exc:
        raise ForecastIntegrityError(f"forecast alpha plan unusable at {path}: {exc}") from exc


class ExclusionRequest(BaseModel):
    """The owner's approval to drop one symbol's session because its data is broken."""

    model_config = _FROZEN
    symbol: str = Field(min_length=1)
    session: date
    approved_by: str = Field(min_length=1)
    approved_on: date


class _ExclusionFile(BaseModel):
    model_config = _FROZEN
    rule: str
    exclusions: tuple[ExclusionRequest, ...]


def load_exclusions(path: Path | None = None) -> tuple[ExclusionRequest, ...]:
    path = path or EXCLUSIONS_PATH
    try:
        return _ExclusionFile.model_validate_json(path.read_text()).exclusions
    except (OSError, ValidationError) as exc:
        raise ForecastIntegrityError(f"exclusion list unusable at {path}: {exc}") from exc


# ------------------------------------------------------------------ bodies
class Exclusion(ExclusionRequest):
    fault: str  # found by governance with the fixed rule, never the requester's claim


class LadderRun(BaseModel):
    model_config = _FROZEN
    report: dict[str, JsonValue]

    def passed(self) -> set[str]:
        steps = self.report.get("steps")
        rows = steps if isinstance(steps, list) else []
        return {str(s["challenger"]) for s in rows if isinstance(s, dict) and s["passed"] is True}


class Batch(BaseModel):
    """One version's forecasts for the session after ``data_session``."""

    model_config = _FROZEN
    forecaster_id: str
    version: str = Field(pattern=_HEX)
    data_session: date
    target_session: date
    issued_at: AwareDatetime
    data_cutoff: AwareDatetime
    inputs_hash: dict[str, str] = Field(min_length=1)
    values: dict[str, dict[Target, float]] = Field(min_length=1)  # symbol -> target -> value
    # forecast_settings.py. Entries made before it existed have none, and still verify.
    settings_hash: str | None = Field(default=None, pattern=_HEX)

    @model_serializer(mode="wrap")
    def _old_format_without_it(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        out: dict[str, Any] = handler(self)
        if self.settings_hash is None:
            del out["settings_hash"]
        return out

    @model_validator(mode="after")
    def _check(self) -> Self:
        if set(self.inputs_hash) != set(self.values):
            raise ValueError("inputs_hash and values must cover the same symbols")
        for v in self.values.values():
            for t, x in v.items():
                if t == "rv" and not x > 0:
                    raise ValueError("a variance forecast must be > 0")
                if t != "rv" and not 0.01 <= x <= 0.99:
                    raise ValueError("a probability must be in [0.01, 0.99]")
        return self


class Outcome(BaseModel):
    """Realized values of one symbol. Band and vol_high are None if undefined."""

    model_config = _FROZEN
    ret: float
    rv: float = Field(gt=0)
    up: bool
    inside_1: bool | None
    inside_165: bool | None


class Resolution(BaseModel):
    model_config = _FROZEN
    session: date
    outcomes: dict[str, Outcome] = Field(min_length=1)
    data_hash: dict[str, str]


class CheckpointTest(BaseModel):
    model_config = _FROZEN
    forecaster_id: str
    version: str = Field(pattern=_HEX)
    target: Target
    first_day: date
    last_day: date
    test: str
    mean: float  # average loss improvement over the baseline
    t: float
    p: float = Field(ge=0, le=1)
    beats_baseline: bool


class CheckpointRun(BaseModel):
    """Tests that reached one planned day count together. Written once, never revised:
    a later outcome or registration cannot re-open or re-spend a checkpoint."""

    model_config = _FROZEN
    days: int
    alpha: float
    trials: int = Field(ge=1)  # registered (version, target) pairs at the time
    tests: tuple[CheckpointTest, ...] = Field(min_length=1)


# The first three are the old format; the others are written only from B2 on.
MissedReason = Literal["halted", "no_data", "late", "rejected", "wrong_feed", "incomplete_data",
                       "settings_mismatch", "out_of_range", "chain_broken"]  # fmt: skip


class Missed(BaseModel):
    """Versions with no forecast from ``data_session`` when its lock passed. Written
    once; nothing is ever backfilled (owner, 5A.2b)."""

    model_config = _FROZEN
    data_session: date
    reason: MissedReason
    versions: tuple[str, ...] = Field(min_length=1)


class Void(BaseModel):
    """A day forecasts were made for on which the exchange never opened (owner, 5A.2b).
    It names no forecaster: it applies to every forecast for that day alike. They stay in
    the ledger, are never scored, and the day is neither missed nor a checkpoint day."""

    model_config = _FROZEN
    session: date
    calendar_fetched_on: date


Kind = Literal["ladder", "version", "batch", "resolution", "checkpoint", "exclusion", "missed",
               "void"]  # fmt: skip
_BODY: Final[dict[str, type[BaseModel]]] = {
    "ladder": LadderRun, "version": FrozenForecaster, "batch": Batch, "resolution": Resolution,
    "checkpoint": CheckpointRun, "exclusion": Exclusion, "missed": Missed,
    "void": Void,
}  # fmt: skip


def session_after(calendar: MarketCalendar, s: Session) -> Session:
    nxt = calendar.session_on(calendar.exchange_date(calendar.next_open(s.close_utc)))
    if nxt is None:
        raise ForecastIntegrityError("calendar disagrees with itself")
    return nxt


class ForecastEntry(BaseModel):
    model_config = _FROZEN
    seq: int = Field(ge=1)
    timestamp: UtcDatetime  # governance's clock, never the forecaster's claim
    actor: str = Field(min_length=1, max_length=128)
    kind: Kind
    body: dict[str, JsonValue]
    prev_hash: str = Field(pattern=_HEX)
    hash: str = Field(pattern=_HEX)

    def compute_hash(self) -> str:
        blob = json.dumps(self.model_dump(mode="json", exclude={"hash"}), sort_keys=True,
                          separators=(",", ":"), ensure_ascii=True)  # fmt: skip
        return hashlib.sha256(blob.encode()).hexdigest()

    def parsed(self) -> BaseModel:
        return _BODY[self.kind].model_validate(self.body)


def _verify(entries: Sequence[ForecastEntry]) -> None:
    prev = GENESIS_HASH
    for i, e in enumerate(entries, start=1):
        if e.seq != i or e.prev_hash != prev or e.compute_hash() != e.hash:
            raise ForecastIntegrityError(f"forecast ledger broken at position {i}")
        prev = e.hash


# ----------------------------------------------------------------- storage
class FileObjects:
    """``Objects`` in a local directory: the uncounted rehearsal ledger."""

    def __init__(self, root: Path) -> None:
        self._root = root

    def create(self, name: str, data: bytes) -> bool:
        p = self._root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".{p.name}.{os.getpid()}")
        tmp.write_bytes(data)
        try:
            os.link(tmp, p)  # atomic: never overwrites, never leaves half an entry
        except FileExistsError:
            return False
        finally:
            tmp.unlink()
        return True

    def read(self, name: str) -> bytes | None:
        p = self._root / name
        return p.read_bytes() if p.is_file() else None

    def put(self, name: str, data: bytes) -> None:
        p = self._root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(f".{p.name}.{os.getpid()}")
        tmp.write_bytes(data)
        tmp.replace(p)


def forecast_store(objects: Objects) -> ObjectChainStore[ForecastEntry]:
    return ObjectChainStore(objects, prefix=PREFIX, model=ForecastEntry, verify=_verify,
                            integrity_error=ForecastIntegrityError)  # fmt: skip


# ------------------------------------------------------------------ ledger
# Governance's own rebuild: (symbol, last session, excluded sessions of that symbol).
Inputs = Callable[[str, date, Collection[date]], DailySeries]
Fault = Callable[[str, date], str | None]  # the fixed data-fault rule
Check = Callable[[Sequence[ForecastEntry], datetime], None]


class ForecastLedger:
    def __init__(  # noqa: PLR0913 - keyword-only wiring
        self,
        store: ObjectChainStore[ForecastEntry],
        *,
        anchor: HeadAnchor,
        clock: Clock,
        audit: AuditLog,
        calendar: MarketCalendar,
        inputs: Inputs,
        fault: Fault,
        plan: AlphaPlan,
        vol_cut: dict[str, float],
        approved: Callable[[str], bool],
        calendar_on: date | None = None,
        settings_hash: str | None = None,
        require_settings: bool = False,
    ) -> None:
        """``calendar_on``: the exchange date the calendar was fetched (None: a local
        rehearsal, which can void nothing). ``approved(version)``: is this exact version
        one the owner reviewed in git? ``settings_hash``: governance's own; a new batch with
        another one is refused, and one without any if ``require_settings``. Entries already
        in the ledger are never compared with it."""
        self._store, self._anchor, self._clock = store, anchor, clock
        self._audit, self._cal, self._inputs, self._fault = audit, calendar, inputs, fault
        self.plan, self.vol_cut, self._approved = plan, dict(vol_cut), approved
        self.calendar_on = calendar_on
        self._settings_hash, self._require_settings = settings_hash, require_settings

    # ------------------------------------------------------------- reading
    def entries(self) -> list[ForecastEntry]:
        out = self._store.entries()
        for pause in HEAD_WAITS_S:
            if not self._one_ahead(out):
                break
            time.sleep(pause)  # an overlapping run may be between its entry and checkpoint
            out = self._store.entries()
        self._check_head(out)
        return out

    def _one_ahead(self, cur: Sequence[ForecastEntry]) -> bool:
        if not cur:
            return False
        return self._anchor.read() == (cur[-2].hash if len(cur) > 1 else None)

    def _check_head(self, cur: Sequence[ForecastEntry]) -> None:
        head = cur[-1].hash if cur else None
        if self._anchor.read() != head:
            raise ForecastIntegrityError("ledger head differs from its checkpoint")

    def versions(self) -> dict[str, FrozenForecaster]:
        return _versions(self.entries())

    def batches(self) -> list[Batch]:
        return [Batch.model_validate(e.body) for e in self.entries() if e.kind == "batch"]

    def resolutions(self) -> dict[date, Resolution]:
        rs = [Resolution.model_validate(e.body) for e in self.entries() if e.kind == "resolution"]
        return {r.session: r for r in rs}

    def excluded(self, symbol: str) -> frozenset[date]:
        return _excluded(self.entries()).get(symbol, frozenset())

    def exclusions(self) -> list[Exclusion]:
        return [Exclusion.model_validate(e.body) for e in self.entries() if e.kind == "exclusion"]

    def void(self) -> set[tuple[str, date]]:
        """(symbol, target session) pairs that can never be scored: an excluded session,
        and the one after it, whose return would start from the excluded close."""
        out = set()
        for x in self.exclusions():
            s = self._cal.session_on(x.session)
            if s is None:
                raise ForecastIntegrityError(f"excluded {x.session} is not a session")
            out |= {(x.symbol, x.session), (x.symbol, self.next_session(s).day)}
        return out

    def checkpoint_runs(self) -> list[CheckpointRun]:
        return _checkpoint_runs(self.entries())

    def trial_count(self) -> int:
        """Every (version, target) ever registered."""
        return sum(len(v.targets) for v in self.versions().values())

    # ----------------------------------------------------------- appending
    def _append(  # noqa: PLR0913, PLR0917 - internal
        self, actor: str, kind: Kind, body: BaseModel, check: Check,
        deadline: datetime | None = None, note: dict[str, JsonValue] | None = None,
    ) -> ForecastEntry:  # fmt: skip
        data = body.model_dump(mode="json")

        def build(cur: Sequence[ForecastEntry]) -> ForecastEntry:
            self._check_head(cur)
            check(cur, self._clock.now())
            now = self._clock.now()  # again: the checks may rebuild inputs, which is slow
            if deadline is not None and now > deadline:
                raise ForecastRefused("late: the lock after the close has passed")
            tmp = ForecastEntry(
                seq=len(cur) + 1, timestamp=now, actor=actor, kind=kind, body=data,
                prev_hash=cur[-1].hash if cur else GENESIS_HASH, hash=GENESIS_HASH,
            )  # fmt: skip
            return tmp.model_copy(update={"hash": tmp.compute_hash()})

        def commit(e: ForecastEntry) -> None:
            self._note(actor, kind, {"seq": e.seq, "hash": e.hash, **(note or {})}, "recorded")
            self._anchor.write(e.seq, e.hash, self._clock.now())

        try:
            return self._store.append(build, commit)
        except ForecastRefused as exc:
            digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
            self._note(
                actor, kind, {"body_sha256": digest, **(note or {})}, f"refused: {exc}"[:256]
            )
            raise

    def _note(self, actor: str, kind: str, inputs: dict[str, JsonValue], outcome: str) -> None:
        self._audit.append(actor=actor, action=f"forecast_ledger.{kind}", inputs=inputs,
                           outcome=outcome)  # fmt: skip

    def audit_refusal(self, actor: str, why: str, size: int) -> None:
        self._note(actor, "parse", {"bytes": size}, f"refused: {why}"[:256])

    def record_ladder(self, *, actor: str, report: dict[str, Any]) -> ForecastEntry:
        return self._append(actor, "ladder", LadderRun(report=report), lambda _c, _n: None)

    def register(self, *, actor: str, forecaster: FrozenForecaster) -> ForecastEntry:
        f = forecaster

        def check(cur: Sequence[ForecastEntry], _now: datetime) -> None:
            if f.version in _versions(cur):
                raise ForecastRefused("this version is already registered")
            if f.version not in self.plan.added_versions and any(e.kind == "batch" for e in cur):
                raise ForecastRefused("forecasting has started: a new forecaster needs a new "
                                      "owner-approved alpha plan")  # fmt: skip
            if not self._approved(f.version):
                raise ForecastRefused("not one of the owner-reviewed frozen versions")
            sealed = load_policy().holdout_start
            if any(x.fit_through >= sealed for x in f.fits.values()):
                raise ForecastRefused(f"parameters were fitted on data from {sealed} or later")
            if any(k != x.symbol for k, x in f.fits.items()):
                raise ForecastRefused("a fit is filed under another symbol")
            if len({x.model for x in f.fits.values()}) != 1:
                raise ForecastRefused("one version uses one model")
            if "vol_high" in f.targets and f.vol_cut != self.vol_cut:
                raise ForecastRefused("vol_high cut differs from governance's")
            if f.forecaster_id in REFERENCES:
                if REFERENCES[f.forecaster_id] != f.model:
                    raise ForecastRefused(f"{f.forecaster_id} is reserved for its reference model")
                return
            runs = [LadderRun.model_validate(e.body) for e in cur if e.kind == "ladder"]
            if not any(f.model in r.passed() for r in runs):
                raise ForecastRefused(f"{f.model} has not beaten its parent in a recorded ladder")

        return self._append(actor, "version", f, check)

    def submit(self, *, actor: str, batch: Batch) -> ForecastEntry:
        def check(cur: Sequence[ForecastEntry], now: datetime) -> None:
            self._check_batch(cur, batch, now)

        s = self._session(batch.data_session)
        lock = None if s is None else s.close_utc + timedelta(minutes=self.plan.lock_minutes)
        return self._append(actor, "batch", batch, check, lock)

    def _check_settings(self, b: Batch) -> None:
        if b.settings_hash is None and self._require_settings:
            raise ForecastRefused("settings mismatch: the forecast names no settings")
        if b.settings_hash is not None and b.settings_hash != self._settings_hash:
            raise ForecastRefused("settings mismatch: made under other settings")

    def _check_batch(self, cur: Sequence[ForecastEntry], b: Batch, now: datetime) -> None:
        f = _versions(cur).get(b.version)
        if f is None or f.forecaster_id != b.forecaster_id:
            raise ForecastRefused("unregistered forecaster version")
        self._check_settings(b)
        s = self._session(b.data_session)
        if s is None:
            raise ForecastRefused(f"{b.data_session} is not a known session")
        if b.data_cutoff != s.close_utc:
            raise ForecastRefused("data cutoff is not the regular-session close")
        if not s.close_utc <= b.issued_at <= now:
            raise ForecastRefused("issued_at is outside [close, now]")
        if now > s.close_utc + timedelta(minutes=self.plan.lock_minutes):
            raise ForecastRefused("late: the lock after the close has passed")
        if b.target_session != self.next_session(s).day:
            raise ForecastRefused("target is not the next session")
        mine = (e.body for e in cur if e.kind == "batch" and e.body["version"] == b.version)
        if any(x["target_session"] == b.target_session.isoformat() for x in mine):
            raise ForecastRefused("this version already forecast that session")
        if set(b.values) != set(f.fits) or any(set(v) != set(f.targets) for v in b.values.values()):
            raise ForecastRefused("a batch must cover every registered symbol and target")
        self._check_values(cur, f, b)

    def _check_values(self, cur: Sequence[ForecastEntry], f: FrozenForecaster, b: Batch) -> None:
        for sym, claimed in b.inputs_hash.items():
            series = self._inputs(sym, b.data_session, _excluded(cur).get(sym, ()))
            if series.data_hash() != claimed:
                raise ForecastRefused(f"{sym}: inputs_hash differs from governance's inputs")
            wrong = LIMITS.problem(series) or LIMITS.forecast_problem(sym, b.values[sym])
            if wrong is not None:
                raise ForecastRefused(f"out of range: {wrong}")
            # The numbers must be the registered model's own. Anything else is another,
            # uncounted forecaster (or a sabotaged baseline) under a registered name.
            try:
                own = f.forecast(series)
            except FitError as exc:
                raise ForecastRefused(f"{sym}: the registered model cannot forecast: {exc}"
                                      ) from exc  # fmt: skip
            if any(not math.isclose(own[t], x, rel_tol=1e-9) for t, x in b.values[sym].items()):
                raise ForecastRefused(f"{sym}: values are not the registered model's forecast")

    def _session(self, day: date) -> Session | None:
        """For a date somebody claims: one outside the calendar is refused, not an error,
        so a forged message cannot stop the queue."""
        try:
            return self._cal.session_on(day)
        except CalendarDataError:
            return None

    def next_session(self, s: Session) -> Session:
        return session_after(self._cal, s)

    def final_at(self, s: Session) -> datetime:
        """Outcomes wait one more session (owner), so a late dividend or bar is in."""
        return self.next_session(s).close_utc

    def exclude(self, *, actor: str, request: ExclusionRequest) -> ForecastEntry:
        """Drop a session with an objective data fault, before it is scored. Its forecasts
        stay in the ledger and count as missing."""
        r = request
        fault = self._fault(r.symbol, r.session)
        body = Exclusion(**r.model_dump(), fault=fault or "none")

        def check(cur: Sequence[ForecastEntry], now: datetime) -> None:
            s = self._cal.session_on(r.session)
            if s is None or now < self.final_at(s):
                raise ForecastRefused("too early: the data may still arrive")
            if fault is None:
                raise ForecastRefused("no data fault by the fixed rule")
            day = r.session.isoformat()
            if any(e.kind == "resolution" and e.body["session"] == day for e in cur):
                raise ForecastRefused("that session is already scored")
            if r.session in _excluded(cur).get(r.symbol, ()):
                raise ForecastRefused("already excluded")

        return self._append(actor, "exclusion", body, check)

    def resolve(self, *, actor: str, resolution: Resolution) -> ForecastEntry:
        r = resolution

        def check(cur: Sequence[ForecastEntry], now: datetime) -> None:
            s = self._cal.session_on(r.session)
            if s is None or now < self.final_at(s):
                raise ForecastRefused("not final: the next session has not closed")
            day = r.session.isoformat()
            if r.session in _voided(cur):
                raise ForecastRefused("voided: the exchange did not open that day")
            if any(e.kind == "resolution" and e.body["session"] == day for e in cur):
                raise ForecastRefused("already resolved")

        return self._append(actor, "resolution", r, check)

    def voids(self) -> list[Void]:
        return [Void.model_validate(e.body) for e in self.entries() if e.kind == "void"]

    def voided(self) -> frozenset[date]:
        return _voided(self.entries())

    def record_void(self, *, actor: str, session: date) -> ForecastEntry:
        """Void a target day the exchange never opened. Only governance holds a ledger, and
        no queue message can ask for this. Anything short of proof is refused."""
        on = self.calendar_on
        if on is None:
            raise ForecastRefused("no dated calendar: nothing can be voided")
        day = session.isoformat()

        def check(cur: Sequence[ForecastEntry], _now: datetime) -> None:
            if on < session:
                raise ForecastRefused(f"stale calendar: fetched {on}, before {day}")
            try:
                had = self._cal.session_on(session) is not None
            except CalendarDataError as exc:
                raise ForecastRefused(f"the calendar does not cover {day}") from exc
            if had:
                raise ForecastRefused(f"{day} had a session")
            proof = {"resolution": "session", "batch": "data_session"}
            if any(e.kind in proof and e.body[proof[e.kind]] == day for e in cur):
                raise ForecastRefused(f"{day} had a session: the ledger holds its data")
            if session in _voided(cur):
                raise ForecastRefused("already voided")
            if not any(e.kind == "batch" and e.body["target_session"] == day for e in cur):
                raise ForecastRefused(f"no forecast was made for {day}")

        return self._append(actor, "void", Void(session=session, calendar_fetched_on=on), check,
                            note={"session": day})  # fmt: skip

    def missed(self) -> list[Missed]:
        return [Missed.model_validate(e.body) for e in self.entries() if e.kind == "missed"]

    def record_missed(self, *, actor: str, missed: Missed) -> ForecastEntry:
        """The ledger checks the claim itself: the lock has passed and none of the named
        versions, all registered in time, has a forecast from that session."""
        m = missed
        day = m.data_session.isoformat()

        def check(cur: Sequence[ForecastEntry], now: datetime) -> None:
            s = self._cal.session_on(m.data_session)
            if s is None:
                raise ForecastRefused(f"{day} is not a session")
            if self.calendar_on is not None and self.calendar_on < m.data_session:
                raise ForecastRefused(f"stale calendar: fetched {self.calendar_on}, before {day}")
            if m.data_session in _voided(cur):
                raise ForecastRefused(f"{day} is voided")
            lock = s.close_utc + timedelta(minutes=self.plan.lock_minutes)
            if now <= lock:
                raise ForecastRefused("too early: the lock has not passed")
            if any(e.kind == "missed" and e.body["data_session"] == day for e in cur):
                raise ForecastRefused("already recorded as missed")
            in_time = {
                FrozenForecaster.model_validate(e.body).version
                for e in cur
                if e.kind == "version" and e.timestamp <= lock
            }
            sent = {e.body["version"] for e in cur
                    if e.kind == "batch" and e.body["data_session"] == day}  # fmt: skip
            if len(set(m.versions)) != len(m.versions) or not set(m.versions) <= in_time - sent:
                raise ForecastRefused("a named version was not due or did forecast")

        return self._append(actor, "missed", m, check)

    def record_checkpoint(self, *, actor: str, run: CheckpointRun) -> ForecastEntry:
        def check(cur: Sequence[ForecastEntry], _now: datetime) -> None:
            if (run.days, run.alpha) not in {(c.days, c.alpha) for c in self.plan.checkpoints}:
                raise ForecastRefused("not a planned checkpoint")
            if run.trials != sum(len(v.targets) for v in _versions(cur).values()):
                raise ForecastRefused("trial count is stale")
            done = {(r.days, t.version, t.target) for r in _checkpoint_runs(cur) for t in r.tests}
            if any((run.days, t.version, t.target) in done for t in run.tests):
                raise ForecastRefused("this checkpoint was already tested")

        return self._append(actor, "checkpoint", run, check)


def _excluded(entries: Sequence[ForecastEntry]) -> dict[str, frozenset[date]]:
    out: dict[str, set[date]] = {}
    for e in entries:
        if e.kind == "exclusion":
            x = Exclusion.model_validate(e.body)
            out.setdefault(x.symbol, set()).add(x.session)
    return {k: frozenset(v) for k, v in out.items()}


def _voided(entries: Sequence[ForecastEntry]) -> frozenset[date]:
    return frozenset(Void.model_validate(e.body).session for e in entries if e.kind == "void")


def _checkpoint_runs(entries: Sequence[ForecastEntry]) -> list[CheckpointRun]:
    return [CheckpointRun.model_validate(e.body) for e in entries if e.kind == "checkpoint"]


def _versions(entries: Sequence[ForecastEntry]) -> dict[str, FrozenForecaster]:
    fs = [FrozenForecaster.model_validate(e.body) for e in entries if e.kind == "version"]
    return {f.version: f for f in fs}
