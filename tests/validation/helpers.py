"""Registry and engine fixtures for Phase 4B tests (no lake I/O unless stated)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from tests.backtester.helpers import HYP, calendar, risk, zero_costs
from tests.validation.synth import CLOSE, FAMILY, edge_bars, weekdays, window_spec

from kestrel_backtester.engine import BacktestConfig
from kestrel_core.audit import AuditLog
from kestrel_core.bars import Bar
from kestrel_core.market_calendar import MarketCalendar
from kestrel_core.strategy_spec import Hypothesis, StrategySpec
from kestrel_validation.harness import TrialOutcome, run_trial
from kestrel_validation.trials import TrialRegistry, governance_registry


def registry() -> tuple[TrialRegistry, AuditLog]:
    """The governance registry (conftest points it at a temp dir) and its audit."""
    reg = governance_registry()
    return reg, reg.audit_log


def register(reg: TrialRegistry, family: str = FAMILY, hyp: dict[str, str] = HYP) -> None:
    reg.register_family(actor="research-lead", family_id=family,
                        hypothesis=Hypothesis.model_validate(hyp))  # fmt: skip


class World:
    """Synthetic sessions + bars + calendar for engine trials."""

    def __init__(
        self, seed: int, n: int, *, drift: float, start: date = date(2024, 1, 2), **bars: Any
    ):
        self.days = weekdays(start, n)
        self.bars: dict[str, list[Bar]] = edge_bars(seed, self.days, drift_per_min=drift, **bars)
        self.cal: MarketCalendar = calendar(self.days, close=CLOSE)

    def inputs(self, spec: StrategySpec) -> dict[str, Any]:
        """The run inputs shared by run_trial, run_nulls and run_robustness."""
        return {
            "actor": "research-lead", "spec": spec, "bars_1m": self.bars, "actions": (),
            "calendar": self.cal, "costs": zero_costs(spec.universe),
            "config": BacktestConfig(starting_equity=Decimal(100000), risk=risk(spec.universe)),
            "git_sha": "test-sha",
        }  # fmt: skip

    def trial(self, spec: StrategySpec, *, stress: int = 1, **over: Any) -> TrialOutcome:
        kw: dict[str, Any] = {**self.inputs(spec), "stress": stress}
        kw.update(over)
        return run_trial(**kw)


# Ten 8-minute windows across the session; only those near minutes 20-30 overlap
# the planted drift, so most variants have no edge (as in a real search).
GRID = [(e, e + 8) for e in range(1, 50, 5)]


def grid_specs(family: str = FAMILY) -> list[StrategySpec]:
    return [window_spec(e, x, family_id=family) for e, x in GRID]
