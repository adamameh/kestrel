"""Forward lane (Phase 5A.2, owner): data dated on or after ``forward_start``.

Used only to issue and score forecasts. Never for tuning, model choice, strategy
research or a holdout batch. It lives in its own tree (``data/forward``); only the
forecast job and the scorer may import this module (static guard), and the sealed
research reader still refuses these dates.

Policy: config/governance/forward.json. A missing or invalid file raises (fail closed).
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from kestrel_core.adjust import CorporateAction
from kestrel_core.bars import Bar
from kestrel_core.market_calendar import SessionSpec
from kestrel_lake.holdout import load_policy
from kestrel_lake.query import _connect
from kestrel_lake.reader import _read_sessions, actions_from, bars_from
from kestrel_lake.schemas import LakeError
from kestrel_lake.split import pre_holdout_files

__all__ = [
    "FORWARD_ROOT",
    "ForwardPolicy",
    "destination_problem",
    "load_forward_actions",
    "load_forward_bars",
    "load_forward_policy",
    "read_forward_sessions",
]

_REPO: Final = Path(__file__).resolve().parents[4]
FORWARD_POLICY_PATH: Path = _REPO / "config" / "governance" / "forward.json"
FORWARD_ROOT: Path = _REPO / "data" / "forward"


class ForwardPolicy(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    forward_start: date
    allowed_uses: tuple[Literal["forecasting", "scoring"], ...] = Field(min_length=1)
    approved_by: str = Field(min_length=1)
    approved_on: date
    note: str


def load_forward_policy(path: Path | None = None) -> ForwardPolicy:
    path = path or FORWARD_POLICY_PATH
    try:
        p = ForwardPolicy.model_validate_json(path.read_text())
    except (OSError, ValidationError) as exc:
        raise LakeError(f"forward policy unreadable at {path}: {exc}") from exc
    if p.forward_start <= load_policy().holdout_end:
        raise LakeError("the forward lane overlaps the sealed holdout")
    return p


def destination_problem(root: Path, start: date, end: date) -> str | None:
    """Why ingest may not write [start, end] into ``root``; None if it may (F36)."""
    fwd = load_forward_policy().forward_start
    if root.resolve() == FORWARD_ROOT.resolve():
        return None if start >= fwd else f"data/forward holds only dates from {fwd}"
    sealed = load_policy().holdout_start
    if end >= sealed:
        return f"dates from {sealed} may not enter {root}; dates from {fwd} go to data/forward"
    return None


def _checked(root: Path) -> date:
    fwd = load_forward_policy().forward_start
    early = pre_holdout_files(root, fwd)
    if early:
        raise LakeError(f"forward tree holds rows before {fwd}: {early[:3]}")
    return fwd


def load_forward_bars(symbol: str, start: date, end: date, root: Path | None = None) -> list[Bar]:
    root = root or FORWARD_ROOT
    fwd = _checked(root)
    if start < fwd:
        raise LakeError(f"the forward lane starts on {fwd}")
    return bars_from(_connect(root, None), symbol, start, end)


def load_forward_actions(symbols: list[str], root: Path | None = None) -> list[CorporateAction]:
    root = root or FORWARD_ROOT
    _checked(root)
    return actions_from(_connect(root, None), symbols)


def read_forward_sessions(root: Path | None = None) -> list[SessionSpec]:
    root = root or FORWARD_ROOT
    _checked(root)
    return sorted(_read_sessions(root, None), key=lambda s: s.day)
