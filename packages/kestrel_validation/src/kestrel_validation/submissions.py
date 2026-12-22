"""The narrow research -> governance path (Phase 4E; rule 12).

Research identities hold NO grant on the governance bucket and (Phase 5) no
backtester. They can only publish a ``Submission`` to one Pub/Sub topic. The
governance drain, running as kst-governance, decides each message. Owner (4E):
governance runs EVERY backtest, so research submits requests, never results:

* ``family``              register a hypothesis family;
* ``trial_request``       a spec + run config (window, equity, risk, leverage);
                          governance runs it at 1x on its own lake and approved
                          costs, and records it as a trial (ok or error);
* ``robustness_request``  the robustness suite of a trial research requested
                          earlier (named by that submission's id): cost stress
                          1x/2x/3x, block bootstrap, regimes, nulls, perturbation
                          variants, with the GOVERNANCE seed.

Holdout reads, gate records and recorded results are never accepted.

Outcomes:
* decided (``recorded`` / ``refused``): final. A create-only marker object per
  submission id records the outcome (and the ledger entry for a trial), so a
  redelivery is a ``duplicate``. The message is acknowledged.
* not yet (``NotYet``): a dependency is missing (trial before its family,
  robustness before its trial). Nothing is written; the message is retried later
  and, after the subscription's max delivery attempts, dead-lettered (alerted).
* anything else (integrity error, store or lake unavailable) raises: the drain
  stops and leaves the message queued (fail closed).

Pub/Sub does not tell the drain who published: ``actor`` is the submitter's claim
and is recorded as such (``submitted:<actor>``).
"""

from __future__ import annotations

import json
from datetime import datetime
from enum import StrEnum
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from kestrel_core.domain_types import UtcDatetime, ensure_utc
from kestrel_validation.chain_store import Objects
from kestrel_validation.gates import GateRefusedError
from kestrel_validation.harness import TrialFailed
from kestrel_validation.promotion import (
    TrialRequest,
    run_requested_robustness,
    run_requested_trial,
)
from kestrel_validation.trials import (
    DependencyMissing,
    FamilyBody,
    RegistryRefusedError,
    TrialRegistry,
)

__all__ = ["MARKER_PREFIX", "MAX_BYTES", "NotYet", "Outcome", "Submission", "drain_one"]

MARKER_PREFIX: Final = "submissions/"
MAX_BYTES: Final = 200_000  # a spec + run config is a few KB


class NotYet(Exception):  # noqa: N818 - a state: retry later, not an error
    """A dependency is not recorded yet; the message must be retried, not acked."""


class Submission(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    submission_id: str = Field(pattern=r"^[0-9a-f]{32}$")  # uuid4().hex, chosen by research
    submitted_at: UtcDatetime
    actor: str = Field(min_length=1, max_length=96, pattern=r"^[a-z0-9][a-z0-9._-]*$")
    kind: Literal["family", "trial_request", "robustness_request"]
    body: dict[str, JsonValue]


class RobustnessRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    trial_submission_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class Outcome(StrEnum):
    RECORDED = "recorded"
    REFUSED = "refused"
    DUPLICATE = "duplicate"


_BODIES: Final[dict[str, type[BaseModel]]] = {
    "family": FamilyBody, "trial_request": TrialRequest, "robustness_request": RobustnessRequest,
}  # fmt: skip


def _marker(sid: str) -> str:
    return f"{MARKER_PREFIX}{sid}.json"


def _refuse_parse(registry: TrialRegistry, n: int, why: str) -> tuple[Outcome, str]:
    registry.audit_refusal(actor="governance-drain", action="submission.parse",
                           inputs={"bytes": n}, why=why)  # fmt: skip
    return Outcome.REFUSED, why


def drain_one(
    raw: bytes, *, registry: TrialRegistry, markers: Objects, now: datetime
) -> tuple[Outcome, str]:
    """Decide one message. Returns (outcome, detail). Raises ``NotYet`` to retry
    later, and any other exception when nothing could be decided."""
    if len(raw) > MAX_BYTES:
        return _refuse_parse(registry, len(raw), "message too large")
    try:
        sub = Submission.model_validate_json(raw)
    except ValidationError as exc:
        why = f"not a valid submission: {exc.error_count()} errors"
        return _refuse_parse(registry, len(raw), why)
    if markers.read(_marker(sub.submission_id)) is not None:
        return Outcome.DUPLICATE, sub.submission_id
    actor = f"submitted:{sub.actor}"
    outcome, detail = Outcome.RECORDED, ""
    extra: dict[str, Any] = {}
    # Parse the body BEFORE touching the registry: a schema error from reading the
    # ledger itself must surface as an error (not be mistaken for a refusal).
    try:
        body: BaseModel = _BODIES[sub.kind].model_validate(sub.body)
    except ValidationError as exc:
        outcome, detail = Outcome.REFUSED, f"{sub.kind} body fails its schema"
        registry.audit_refusal(actor=actor, action=f"submission.{sub.kind}",
                               inputs={"submission_id": sub.submission_id,
                                       "errors": exc.error_count()}, why=detail)  # fmt: skip
    else:
        try:
            extra = _apply(sub, body, actor, registry, markers)
        except DependencyMissing as exc:
            raise NotYet(str(exc)) from exc
        except TrialFailed as exc:  # the error trial IS recorded: a decision
            detail = str(exc)[:256]
            extra = {"entry_seq": exc.entry.seq, "entry_hash": exc.entry.hash, "status": "error"}
        except (RegistryRefusedError, GateRefusedError) as exc:  # audited where raised
            outcome, detail = Outcome.REFUSED, str(exc)[:256]
    mark = {"submission_id": sub.submission_id, "kind": sub.kind, "actor": sub.actor,
            "outcome": outcome.value, "detail": detail,
            "decided_at": ensure_utc(now).isoformat(), **extra}  # fmt: skip
    # Written after the decision: a crash in between means a redelivery is decided
    # again (a repeated trial key adds no trial to the count), never lost.
    markers.create(_marker(sub.submission_id), json.dumps(mark, sort_keys=True).encode())
    return outcome, detail


def _apply(
    sub: Submission, body: BaseModel, actor: str, registry: TrialRegistry, markers: Objects
) -> dict[str, Any]:
    if isinstance(body, FamilyBody):
        e = registry.register_family(actor=actor, family_id=body.family_id,
                                     hypothesis=body.hypothesis)  # fmt: skip
        return {"entry_seq": e.seq, "entry_hash": e.hash}
    if isinstance(body, TrialRequest):
        out = run_requested_trial(actor=actor, req=body)
        return {"entry_seq": out.entry.seq, "entry_hash": out.entry.hash, "status": "ok"}
    if not isinstance(body, RobustnessRequest):
        raise TypeError(type(body).__name__)
    raw = markers.read(_marker(body.trial_submission_id))
    if raw is None:
        raise DependencyMissing("the requested trial has not been decided yet")
    trial = json.loads(raw)
    if (trial.get("kind") != "trial_request" or trial.get("status") != "ok"
            or trial.get("actor") != sub.actor):  # fmt: skip
        raise RegistryRefusedError("robustness needs an ok trial_request of the same submitter")
    rep = run_requested_robustness(actor=actor, trial_seq=int(trial["entry_seq"]),
                                   trial_hash=str(trial["entry_hash"]))  # fmt: skip
    return {"errors": dict(rep.errors)}
