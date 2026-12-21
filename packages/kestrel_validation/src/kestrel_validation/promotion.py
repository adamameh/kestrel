"""Sealed-holdout access for the promotion job (Phase 4D builds the evaluation).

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

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path

from kestrel_core.adjust import CorporateAction
from kestrel_core.approvals import ApprovalQueue, ApprovalStatus
from kestrel_core.bars import Bar
from kestrel_core.market_calendar import StaticCalendarSource
from kestrel_core.strategy_spec import StrategySpec
from kestrel_lake.holdout import HoldoutGrant, issue_grant
from kestrel_lake.reader import calendar_source, load_actions, load_bars
from kestrel_validation.trials import (
    HoldoutReadBody,
    RegistryRefusedError,
    candidate_hash,
    governance_registry,
)

__all__ = ["HOLDOUT_EXTRA_READ", "HoldoutReader", "open_holdout"]

HOLDOUT_EXTRA_READ = "holdout_extra_read"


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
        yield HoldoutReader(lake_root, grant)
    finally:
        grant.revoke()
