"""Sealed holdout (Phase 4B, CLAUDE.md "Sealed holdout").

Everything in the lake dated on or after ``holdout_start`` is sealed: bars, stored
sessions and corporate actions. The public readers in ``kestrel_lake.reader`` and
``kestrel_lake.query`` refuse or clip it. Only a ``HoldoutGrant`` unseals it, and
only ``kestrel_validation.promotion`` may call ``issue_grant`` (static guard in
tests/validation/test_guards.py). Promotion records the read in the trial registry
before it issues the grant, and refuses a second read of the same candidate.

The boundary comes from the governance config file, never from a caller: no reader
takes a policy argument, so research code cannot pass a later date. A missing or
invalid config seals everything (fail safe).

Limit (DECISIONS.md): this is in-process enforcement. Code that opens the Parquet
files directly bypasses it; static guards forbid that in research, backtester and
validation code. The real wall is IAM: before Phase 5 the holdout moves to a bucket
only the promotion service account can read.
"""

from __future__ import annotations

import weakref
from datetime import date
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from kestrel_lake.schemas import LakeError

__all__ = [
    "POLICY_PATH",
    "HoldoutGrant",
    "HoldoutPolicy",
    "HoldoutSealedError",
    "issue_grant",
    "load_policy",
    "readable_until",
]

POLICY_PATH: Final = Path(__file__).resolve().parents[4] / "config" / "governance" / "holdout.json"
_SEAL_ALL: Final = date.min  # a broken policy seals every date


class HoldoutSealedError(LakeError):
    """A read touched the sealed holdout without a valid grant."""


class HoldoutPolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    holdout_start: date
    holdout_end: date  # last sealed day; later data is the forward lane (5A.2)
    months: int = Field(ge=12, le=24)
    lake_last_session_when_frozen: date
    frozen_on: date
    approved_by: str = Field(min_length=1)
    note: str


def load_policy(path: Path | None = None) -> HoldoutPolicy:
    path = path or POLICY_PATH
    try:
        policy = HoldoutPolicy.model_validate_json(path.read_text())
    except (OSError, ValidationError) as exc:
        raise HoldoutSealedError(f"holdout policy unreadable at {path}: {exc}") from exc
    if policy.holdout_start > policy.lake_last_session_when_frozen:
        raise HoldoutSealedError("holdout_start is after the last session it was frozen against")
    if policy.holdout_end != policy.lake_last_session_when_frozen:
        raise HoldoutSealedError("holdout_end is not the last session it was frozen against")
    return policy


class _Key:
    __slots__ = ()


_GRANT_KEY: Final = _Key()
# Every grant issue_grant made. readable_until accepts only these, so an object
# built with HoldoutGrant.__new__ (skipping __init__) is refused.
_ISSUED: Final[weakref.WeakSet[HoldoutGrant]] = weakref.WeakSet()


class HoldoutGrant:
    """Unseals the holdout for one candidate until revoked. Not constructible
    without the module key; ``issue_grant`` is the only factory."""

    __slots__ = ("__weakref__", "_active", "candidate")

    def __init__(self, candidate: str, key: object) -> None:
        if key is not _GRANT_KEY:
            raise HoldoutSealedError("holdout grants are issued only by promotion")
        if not candidate:
            raise HoldoutSealedError("a grant names its candidate")
        self.candidate = candidate
        self._active = True

    @property
    def active(self) -> bool:
        return self._active

    def revoke(self) -> None:
        """Permanent: also forgets the grant, so setting _active again is useless."""
        self._active = False
        _ISSUED.discard(self)


def issue_grant(candidate: str) -> HoldoutGrant:
    """ONLY kestrel_validation.promotion may call this (static guard)."""
    grant = HoldoutGrant(candidate, _GRANT_KEY)
    _ISSUED.add(grant)
    return grant


def readable_until(grant: HoldoutGrant | None = None) -> date | None:
    """First sealed date for this caller, or None when a live grant unseals all.

    Fail safe: a broken policy file seals every date.
    """
    if grant is not None:
        if not isinstance(grant, HoldoutGrant) or grant not in _ISSUED or not grant.active:
            raise HoldoutSealedError("holdout grant is invalid or revoked")
        return None
    try:
        return load_policy().holdout_start
    except HoldoutSealedError:
        return _SEAL_ALL
