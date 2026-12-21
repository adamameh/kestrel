"""Run stamps: every backtest result carries git SHA, config hash and data hash.

* ``config_hash``  sha256 of the canonical JSON of spec + cost model + run config +
  stress level.
* ``data_hash``    sha256 over every raw 1m bar the run read (symbol, ts, OHLCV,
  trade count, vwap), every corporate action of the universe, and every session
  used, in a fixed order. Same bytes in, same hash out.
* ``git_sha``      ``git rev-parse HEAD`` (+ ``-dirty`` if the tree has changes),
  read by the CLI; library callers pass it in.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from kestrel_core.adjust import CorporateAction
from kestrel_core.bars import Bar
from kestrel_core.strategy_spec import StrategySpec

if TYPE_CHECKING:
    from kestrel_backtester.costs import CostModel
    from kestrel_core.signals import SessionInfo

__all__ = ["RunStamp", "config_hash", "current_git_sha", "data_hash"]


@dataclass(frozen=True)
class RunStamp:
    git_sha: str
    spec_hash: str
    config_hash: str
    data_hash: str

    def as_json(self) -> dict[str, str]:
        return {
            "git_sha": self.git_sha,
            "spec_hash": self.spec_hash,
            "config_hash": self.config_hash,
            "data_hash": self.data_hash,
        }


def config_hash(
    spec: StrategySpec, costs: CostModel, run_config: Mapping[str, Any], stress: int
) -> str:
    blob = {
        "spec": spec.model_dump(mode="json"),
        "costs": costs.model_dump(mode="json"),
        "run": dict(run_config),
        "stress": stress,
    }
    return hashlib.sha256(
        json.dumps(blob, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def data_hash(
    bars: Mapping[str, Sequence[Bar]],
    actions: Sequence[CorporateAction],
    sessions: Sequence[SessionInfo],
) -> str:
    h = hashlib.sha256()
    for sym in sorted(bars):
        for b in bars[sym]:
            h.update(
                f"B|{b.symbol}|{b.ts.isoformat()}|{b.minutes}|{b.open}|{b.high}|{b.low}|"
                f"{b.close}|{b.volume}|{b.trade_count}|{b.vwap}\n".encode()
            )
    syms = set(bars)
    for a in sorted(
        (a for a in actions if a.symbol in syms),
        key=lambda a: (a.symbol, a.ex_date, a.kind, str(a.ratio), str(a.cash)),
    ):
        h.update(f"A|{a.symbol}|{a.ex_date}|{a.kind}|{a.ratio}|{a.cash}\n".encode())
    for s in sorted(sessions, key=lambda s: s.day):
        h.update(
            f"S|{s.day}|{s.open_utc.isoformat()}|{s.close_utc.isoformat()}|"
            f"{s.flatten_start_utc.isoformat()}\n".encode()
        )
    return h.hexdigest()


def current_git_sha(repo: Path) -> str:
    """HEAD of ``repo``, suffixed ``-dirty`` when the working tree has changes."""
    sha = subprocess.run(  # noqa: S603 - fixed argv, local read-only git
        ["git", "-C", str(repo), "rev-parse", "HEAD"],  # noqa: S607
        capture_output=True, text=True, check=True, timeout=30,
    ).stdout.strip()  # fmt: skip
    dirty = subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), "status", "--porcelain"],  # noqa: S607
        capture_output=True, text=True, check=True, timeout=30,
    ).stdout.strip()  # fmt: skip
    return f"{sha}-dirty" if dirty else sha
