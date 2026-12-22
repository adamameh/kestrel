"""The executor's only way to build a signal engine (Phase 4C, owner).

``SignalEngine`` accepts an ``entry_override`` so validation can run random-entry
null strategies through the one code path. The executor must never run one: every
engine it uses comes from ``build_signal_engine``, which builds it WITHOUT an
override and then checks at runtime that none is set (a real exception, not
``assert``, so ``python -O`` cannot strip it). Every decision goes through
``decide``, which checks again before each bar, so an override attached after
construction is caught too. A static guard
(tests/validation/test_guards.py) keeps the executor from naming
``entry_override``, constructing ``SignalEngine`` or calling ``on_bar`` anywhere else.
"""

from __future__ import annotations

from collections.abc import Sequence

from kestrel_core.adjust import CorporateAction
from kestrel_core.bars import Bar
from kestrel_core.signals import PositionView, Signal, SignalEngine
from kestrel_core.strategy_spec import StrategySpec

__all__ = [
    "EntryOverrideInExecutorError",
    "build_signal_engine",
    "check_no_entry_override",
    "decide",
]


class EntryOverrideInExecutorError(RuntimeError):
    """An engine with a validation-only entry override reached the executor path."""


def check_no_entry_override(engine: SignalEngine) -> SignalEngine:
    if engine.has_entry_override:
        raise EntryOverrideInExecutorError(
            "signal engine has an entry_override (validation only); refusing to run it"
        )
    return engine


def build_signal_engine(
    spec: StrategySpec, symbol: str, actions: Sequence[CorporateAction] = ()
) -> SignalEngine:
    return check_no_entry_override(SignalEngine(spec, symbol, actions))


def decide(engine: SignalEngine, bar: Bar, position: PositionView | None) -> Signal:
    """The executor's only call into the engine: re-checks for an override first."""
    return check_no_entry_override(engine).on_bar(bar, position)
