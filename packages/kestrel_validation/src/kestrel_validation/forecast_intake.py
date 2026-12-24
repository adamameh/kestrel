"""Forecast messages -> ledger decisions. Plugs into kestrel_gcp's ``drain`` as its
``decide`` callback, on the forecasts' own topic (owner), or runs in process for the
local rehearsal. Same outcomes as research submissions: recorded, refused, duplicate.

A redelivered identical message is a duplicate; a changed one for the same session is
an edit and is refused. A data or ledger error raises, so the message stays queued
(and is refused as late once the lock has passed: fail closed).
"""

from __future__ import annotations

from collections.abc import Callable, Collection
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from kestrel_models.forecaster import FrozenForecaster
from kestrel_validation.forecast_ledger import Batch, ForecastLedger, ForecastRefused
from kestrel_validation.submissions import Outcome

__all__ = ["BatchMessage", "VersionMessage", "decide_forecast", "decide_unless_halted", "sender",
           "shown"]  # fmt: skip

MAX_BYTES: Final = 200_000
_FROZEN = ConfigDict(frozen=True, extra="forbid")


class VersionMessage(BaseModel):
    model_config = _FROZEN
    kind: Literal["version"] = "version"
    actor: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,95}$")
    body: FrozenForecaster


class BatchMessage(BaseModel):
    model_config = _FROZEN
    kind: Literal["batch"] = "batch"
    actor: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,95}$")
    body: Batch


_MESSAGE: Final[TypeAdapter[VersionMessage | BatchMessage]] = TypeAdapter(
    Annotated[VersionMessage | BatchMessage, Field(discriminator="kind")]
)


ACTOR: Final = "forecast-drain"
HALTED: Final = "forecasting is halted"


def shown(why: str) -> str:
    """A refusal's reason without the part that may quote a computed number."""
    return why.split("cannot forecast", maxsplit=1)[0].strip()


def sender(raw: bytes, known: Collection[str]) -> tuple[str, str]:
    """(forecaster, data session) a message claims, for a log line. Anything but a
    registered name is untrusted text and is not repeated."""
    try:
        body = _MESSAGE.validate_json(raw).body
    except ValidationError:
        body = None
    if isinstance(body, Batch) and body.forecaster_id in known:
        return body.forecaster_id, body.data_session.isoformat()
    return "unknown sender", ""


def decide_unless_halted(
    raw: bytes, ledger: ForecastLedger, halted: Callable[[], bool]
) -> tuple[Outcome, str]:
    """The official drain's callback. The switch is read again for every message, so a
    forecast queued before a halt is refused and acknowledged, so it is not released
    later. (Only if that acknowledgement is lost can it be judged again, before the lock.)"""
    if halted():
        ledger.audit_refusal(ACTOR, HALTED, len(raw))
        return Outcome.REFUSED, HALTED
    return decide_forecast(raw, ledger)


def decide_forecast(raw: bytes, ledger: ForecastLedger) -> tuple[Outcome, str]:
    actor = ACTOR
    if len(raw) > MAX_BYTES:
        ledger.audit_refusal(actor, "message too large", len(raw))
        return Outcome.REFUSED, "message too large"
    try:
        msg = _MESSAGE.validate_json(raw)
    except ValidationError as exc:
        why = f"not a valid forecast message: {exc.error_count()} errors"
        ledger.audit_refusal(actor, why, len(raw))
        return Outcome.REFUSED, why
    body = msg.body.model_dump(mode="json")

    def held() -> bool:
        return any(e.kind == msg.kind and e.body == body for e in ledger.entries())

    if held():
        return Outcome.DUPLICATE, msg.kind
    who = f"submitted:{msg.actor}"
    try:
        if isinstance(msg, VersionMessage):
            ledger.register(actor=who, forecaster=msg.body)
        else:
            ledger.submit(actor=who, batch=msg.body)
    except ForecastRefused as exc:
        if held():  # an overlapping run recorded this very message first
            return Outcome.DUPLICATE, msg.kind
        return Outcome.REFUSED, str(exc)
    return Outcome.RECORDED, msg.kind
