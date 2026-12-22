"""Block-bootstrap Monte Carlo of per-session returns (Phase 4C).

The input is the candidate's DAILY (per-session) P&L series, not its trades, so
streaks of good and bad days stay together. Each path is built from blocks of
``block`` consecutive sessions, with starts drawn uniformly and wrapping around
the end (circular block bootstrap, Politis-Romano 1992), and is cut to the
original length. ``block=1`` is the i.i.d. bootstrap.

For each block size the report gives the distribution (p5/p50/p95 and the mean)
of max drawdown (compounded equity), total return and per-session Sharpe over
``n_paths`` paths. Owner (Phase 4C): the default report runs block sizes 5, 10 and
20 sessions, with 2000 paths. Reported only, no verdict (thresholds are 4D).
"""

from __future__ import annotations

import hashlib
import json
import math
import random
from collections.abc import Sequence
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from kestrel_validation.stats import (
    compounded_return,
    max_drawdown,
    mean,
    quantile,
    sharpe_or_zero,
)

__all__ = [
    "BlockBootstrapResult",
    "BootstrapSettings",
    "Dist",
    "block_bootstrap",
    "bootstrap_paths",
    "result_sha256",
]


class BootstrapSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    seed: int
    n_paths: int = Field(default=2000, ge=10, le=100_000)
    block_sizes: tuple[int, ...] = (5, 10, 20)

    @field_validator("block_sizes")
    @classmethod
    def _blocks(cls, v: tuple[int, ...]) -> tuple[int, ...]:
        if not v or any(b < 1 for b in v) or len(set(v)) != len(v):
            raise ValueError("block_sizes must be distinct positive integers")
        return v

    def as_json(self) -> dict[str, JsonValue]:
        return self.model_dump(mode="json")


@dataclass(frozen=True)
class Dist:
    p05: float
    p50: float
    p95: float
    mean: float

    @classmethod
    def of(cls, xs: Sequence[float]) -> Dist:
        finite = [x for x in xs if math.isfinite(x)]
        if not finite:
            raise ValueError("no finite values")
        return cls(quantile(finite, 0.05), quantile(finite, 0.5), quantile(finite, 0.95),
                   mean(finite))  # fmt: skip

    def as_json(self) -> dict[str, JsonValue]:
        return {"p05": self.p05, "p50": self.p50, "p95": self.p95, "mean": self.mean}


@dataclass(frozen=True)
class BlockBootstrapResult:
    block: int
    n_paths: int
    n_sessions: int
    max_drawdown: Dist
    total_return: Dist
    sharpe: Dist
    observed_max_drawdown: float
    observed_total_return: float
    observed_sharpe: float

    def as_json(self) -> dict[str, JsonValue]:
        return {
            "block": self.block, "n_paths": self.n_paths, "n_sessions": self.n_sessions,
            "max_drawdown": self.max_drawdown.as_json(),
            "total_return": self.total_return.as_json(),
            "sharpe": self.sharpe.as_json(),
            "observed_max_drawdown": self.observed_max_drawdown,
            "observed_total_return": self.observed_total_return,
            "observed_sharpe": self.observed_sharpe if math.isfinite(self.observed_sharpe)
                else None,  # constant non-zero series: inf for ranking, n/a in the ledger
        }  # fmt: skip


def bootstrap_paths(
    returns: Sequence[float], *, block: int, n_paths: int, rng: random.Random
) -> list[list[float]]:
    """``n_paths`` circular-block resamples of ``returns``, each the same length."""
    n = len(returns)
    if n < 2:
        raise ValueError("need at least 2 sessions")
    if not 1 <= block <= n:
        raise ValueError(f"block must be in [1, {n}]")
    paths = []
    for _ in range(n_paths):
        path: list[float] = []
        while len(path) < n:
            start = rng.randrange(n)
            path.extend(returns[(start + j) % n] for j in range(block))
        paths.append(path[:n])
    return paths


def block_bootstrap(
    returns: Sequence[float], settings: BootstrapSettings
) -> tuple[BlockBootstrapResult, ...]:
    out = []
    for block in settings.block_sizes:
        # Seeded simulation RNG (reproducible from the record), not cryptography.
        rng = random.Random(f"kestrel-bootstrap:{settings.seed}:{block}")  # noqa: S311
        paths = bootstrap_paths(returns, block=block, n_paths=settings.n_paths, rng=rng)
        out.append(BlockBootstrapResult(
            block=block, n_paths=settings.n_paths, n_sessions=len(returns),
            max_drawdown=Dist.of([max_drawdown(p) for p in paths]),
            total_return=Dist.of([compounded_return(p) for p in paths]),
            sharpe=Dist.of([sharpe_or_zero(p) for p in paths]),
            observed_max_drawdown=max_drawdown(returns),
            observed_total_return=compounded_return(returns),
            observed_sharpe=sharpe_or_zero(returns),
        ))  # fmt: skip
    return tuple(out)


def result_sha256(results: Sequence[BlockBootstrapResult]) -> str:
    blob = json.dumps([r.as_json() for r in results], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()
