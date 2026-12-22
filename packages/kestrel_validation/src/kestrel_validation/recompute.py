"""Gate-job recomputation of robustness evidence (Phase 4E, owner: pre-Phase-5).

The gates never trust a recorded null, bootstrap or regime summary. For each of
those tests the gate job takes only the recorded PARAMETERS (seed, counts, block
sizes, regime periods) and re-runs the computation itself on the replayed
candidate (``replay_trial`` output: the same result, sessions and returns the
recorded trial produced, proven by the returns hash). The recomputed body is what
the gate judges. When the recorded summary or result hash differs from the
recomputation the gate FAILS (the evidence was wrong or tampered with), and when
the recomputation itself errors the gate is CANNOT_EVALUATE.

Pure: no ledger reads or writes. Governance-only (static guard: only
``kestrel_validation.promotion`` imports this module).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Final

from kestrel_backtester.costs import CostModel
from kestrel_backtester.engine import BacktestConfig, BacktestResult
from kestrel_core.adjust import CorporateAction
from kestrel_core.bars import Bar
from kestrel_core.market_calendar import MarketCalendar
from kestrel_core.strategy_spec import StrategySpec
from kestrel_validation.bootstrap import BootstrapSettings, block_bootstrap, result_sha256
from kestrel_validation.harness import null_runner
from kestrel_validation.null import NullSettings, simulate_nulls
from kestrel_validation.regimes import RegimeConfig, regime_slices
from kestrel_validation.trials import RobustnessBody

__all__ = ["RECOMPUTED_TESTS", "Mismatch", "Replayed", "recompute"]

RECOMPUTED_TESTS: Final = ("bootstrap", "null", "regimes")


class Mismatch(Exception):  # noqa: N818 - a verdict, not an error: the gate FAILS
    """The recorded summary or hash differs from the gate job's recomputation."""


@dataclass(frozen=True)
class Replayed:
    """The candidate as the gate job replayed it (never caller-supplied)."""

    spec: StrategySpec
    bars_1m: Mapping[str, Sequence[Bar]]
    actions: Sequence[CorporateAction]
    calendar: MarketCalendar
    costs: CostModel
    config: BacktestConfig
    git_sha: str
    result: BacktestResult
    sessions: tuple[date, ...]
    returns: tuple[float, ...]


def _canon(v: Any) -> str:
    return json.dumps(v, sort_keys=True, separators=(",", ":"))


def _bootstrap(rec: RobustnessBody, c: Replayed) -> tuple[dict[str, Any], str]:
    bs = BootstrapSettings.model_validate(rec.params)
    out = block_bootstrap(c.returns, bs)
    return {"blocks": [b.as_json() for b in out]}, result_sha256(out)


def _null(rec: RobustnessBody, c: Replayed) -> tuple[dict[str, Any], str]:
    ns = NullSettings.model_validate(rec.params)
    backtest = null_runner(spec=c.spec, bars_1m=c.bars_1m, actions=c.actions,
                           calendar=c.calendar, costs=c.costs, config=c.config,
                           git_sha=c.git_sha, sessions=c.sessions)  # fmt: skip
    res = simulate_nulls(
        backtest, spec=c.spec, bars_1m=c.bars_1m, calendar=c.calendar,
        candidate=c.result, candidate_returns=c.returns, settings=ns,
    )  # fmt: skip
    return res.summary(), res.sha256()


def _regimes(c: Replayed, cfg: RegimeConfig) -> tuple[dict[str, Any], str]:
    # The periods come from the governance file, never from the record (the gate
    # also refuses a record whose periods differ from it).
    exits = [MarketCalendar.exchange_date(t.exit_ts) for t in c.result.trades]
    out = regime_slices(c.sessions, c.returns, exits, cfg, calendar=c.calendar)
    rows = [s.as_json() for s in out]
    return {"slices": rows}, _sha(rows)


def _sha(obj: Any) -> str:  # same hash as robustness._sha
    return hashlib.sha256(_canon(obj).encode()).hexdigest()


def recompute(
    test: str,
    recorded: RobustnessBody,
    candidate: Replayed,
    *,
    regimes: RegimeConfig | None = None,
    expected_seed: int | None = None,
) -> RobustnessBody:
    """Re-run ``test`` from ``recorded``'s parameters on ``candidate``.

    Returns the recorded body with the RECOMPUTED summary and hash (an error
    record is returned unchanged: the gate already treats it as cannot-evaluate).
    Raises ``Mismatch`` when the recorded summary or hash disagrees, and any other
    exception when the recomputation cannot run (the caller maps it to
    CANNOT_EVALUATE)."""
    if test not in RECOMPUTED_TESTS or recorded.test != test:
        raise ValueError(f"cannot recompute {test!r} from a {recorded.test!r} record")
    if recorded.status != "ok":
        return recorded
    if (
        test in ("bootstrap", "null")
        and expected_seed is not None
        and (recorded.params.get("seed") != expected_seed)
    ):
        # 4E (owner): governance picks the seed; any other seed is not its run.
        raise Mismatch(f"recorded {test} seed is not the governance seed for this candidate")
    if test == "bootstrap":
        summary, sha = _bootstrap(recorded, candidate)
    elif test == "null":
        summary, sha = _null(recorded, candidate)
    else:
        if regimes is None:
            raise ValueError("governance regime config unreadable")
        want = [p.model_dump(mode="json") for p in regimes.periods]
        if recorded.params.get("source") != "config/governance" or (
            recorded.params.get("periods") != want
        ):
            return recorded  # the gate refuses it (cannot evaluate): not comparable
        summary, sha = _regimes(candidate, regimes)
    # Compare as stored JSON (the ledger round-trips through JSON).
    summary = json.loads(_canon(summary))
    if sha != recorded.result_sha256:
        raise Mismatch(f"recorded {test} result hash differs from the gate job's recomputation")
    if _canon(summary) != _canon(recorded.summary):
        raise Mismatch(f"recorded {test} summary differs from the gate job's recomputation")
    return recorded.model_copy(update={"summary": summary, "result_sha256": sha})
