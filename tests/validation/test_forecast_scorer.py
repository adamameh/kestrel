"""Resolution, scores, and what the checkpoints may and may not conclude."""

from __future__ import annotations

import math
from collections.abc import Callable, Collection
from datetime import UTC, date, datetime, timedelta

import numpy as np
import pytest
from tests.validation.forecast_world import CUT, DAYS, SYMS, World, forecaster, series

from kestrel_models.base import DailySeries
from kestrel_models.forecaster import FrozenForecaster, Target, band_variance
from kestrel_validation.forecast_ledger import (
    AlphaPlan,
    Batch,
    Checkpoint,
    CheckpointRun,
    ForecastLedger,
    ForecastRefused,
    Outcome,
    Resolution,
    load_alpha_plan,
)
from kestrel_validation.forecast_scorer import (
    checkpoints,
    outcome_of,
    record_checkpoints,
    resolve_due,
    score,
)


def test_outcome_bands_use_only_earlier_sessions() -> None:
    s = series("AAA", DAYS[:25])
    o, v = outcome_of(s), band_variance(s.slice(0, 24))
    assert o.inside_1 == (abs(s.ret[-1]) <= math.sqrt(v))
    assert o.up == (s.ret[-1] > 0)
    assert outcome_of(s.slice(0, 20)).inside_1 is None  # 19 earlier sessions: undefined


def test_resolution_waits_for_the_close_and_counts_missing_data() -> None:
    w = World()
    f = forecaster("coin_flip", "coin_flip", "up")
    w.ledger.register(actor="t", forecaster=f)
    for d in DAYS[:3]:
        w.at(d, 5)
        w.ledger.submit(actor="t", batch=w.batch(f, d))
    w.clock.set(w.close(DAYS[2]) - timedelta(seconds=1))
    assert resolve_due(w.ledger, w.cal, w.inputs, w.clock.now(), actor="t") == ([], {})
    w.broken.add(DAYS[2])
    w.clock.set(w.close(DAYS[4]) - timedelta(seconds=1))  # DAYS[3] is closed, not final
    done, pending = resolve_due(w.ledger, w.cal, w.inputs, w.clock.now(), actor="t")
    assert (done, list(pending)) == ([DAYS[1]], [DAYS[2]])
    (s,) = score(w.ledger)
    assert (s.days, s.unresolved) == (1, 2)
    w.broken.clear()
    w.at(DAYS[4], 0)
    done, pending = resolve_due(w.ledger, w.cal, w.inputs, w.clock.now(), actor="t")
    assert (done, pending) == ([DAYS[2], DAYS[3]], {})
    assert resolve_due(w.ledger, w.cal, w.inputs, w.clock.now(), actor="t") == ([], {})
    (s,) = score(w.ledger)
    assert (s.days, s.unresolved, s.brier, s.hit_rate) == (3, 0, 0.25, 0.5)


# ------------------------------------------------------- long synthetic records
COIN = forecaster("coin_flip", "coin_flip", "up")
CAND = forecaster("momentum", "momentum", "up")
ROLL = forecaster("rolling_std", "rolling_std", "rv")
VOL = forecaster("garch11", "garch11", "rv")
Rule = Callable[[np.random.Generator, float], float]  # (rng, realized) -> forecast
Rules = dict[str, tuple[FrozenForecaster, Rule]]


class Record(ForecastLedger):
    """A ledger view over ready-made batches and resolutions (no chain)."""

    def __init__(self, fs: Rules, target: Target, n: int, seed: int, extra: int = 0) -> None:
        self.plan, self.vol_cut = load_alpha_plan(), dict(CUT)
        self._fs, self._extra = {f.version: f for f, _ in fs.values()}, extra
        r = np.random.default_rng(seed)
        self._b: list[Batch] = []
        self._r: dict[date, Resolution] = {}
        t0 = datetime(2027, 1, 4, 22, tzinfo=UTC)
        for i in range(n):
            day = date(2027, 1, 5) + timedelta(i)
            out = {s: Outcome(ret=float(x), rv=float(r.chisquare(20) / 20), up=bool(x > 0),
                              inside_1=None, inside_165=None)
                   for s, x in zip(SYMS, r.standard_normal(2), strict=True)}  # fmt: skip
            self._r[day] = Resolution(session=day, outcomes=out, data_hash={})
            for f, rule in fs.values():
                vals: dict[str, dict[Target, float]] = {
                    s: {target: rule(r, o.rv if target == "rv" else float(o.up))}
                    for s, o in out.items()
                }
                self._b.append(Batch(
                    forecaster_id=f.forecaster_id, version=f.version,
                    data_session=day - timedelta(1), target_session=day, issued_at=t0,
                    data_cutoff=t0, inputs_hash=dict.fromkeys(SYMS, "x"), values=vals,
                ))  # fmt: skip

    def versions(self) -> dict[str, FrozenForecaster]:
        return self._fs

    def batches(self) -> list[Batch]:
        return self._b

    def resolutions(self) -> dict[date, Resolution]:
        return self._r

    def checkpoint_runs(self) -> list[CheckpointRun]:
        return []

    def void(self) -> set[tuple[str, date]]:
        return set()

    def voided(self) -> frozenset[date]:
        return frozenset()

    def trial_count(self) -> int:
        return len(self._fs) + self._extra


def _direction(rule: Rule, n: int, seed: int, extra: int = 0) -> Record:
    fs: Rules = {
        "c": (COIN, lambda _r, _y: 0.5),
        "m": (CAND, rule),
    }
    return Record(fs, "up", n, seed, extra)


def _slow_noise(seed: int) -> Rule:
    """Noise whose size drifts slowly, so its losses are autocorrelated."""
    r = np.random.default_rng([seed, 99])
    level = 0.0

    def rule(_r: np.random.Generator, _y: float) -> float:
        nonlocal level
        level = 0.9 * level + 0.05 * r.standard_normal()
        return float(np.clip(0.5 + level, 0.01, 0.99))

    return rule


@pytest.mark.slow
def test_an_equally_good_forecaster_is_proven_at_most_at_the_planned_rate() -> None:
    """A true null: baseline and challenger are the same kind of noise. Two registered
    trials share 5%, so about 2.5% of 300 records may pass. Zero would mean the test
    cannot fire; more than 16 has probability under 1% at 2.5%."""
    false = 0
    for s in range(300):
        fs: Rules = {"c": (COIN, _slow_noise(2 * s)), "m": (CAND, _slow_noise(2 * s + 1))}
        false += any(c.beats_baseline for c in checkpoints(Record(fs, "up", 250, s, extra=0)))
    assert 1 <= false <= 16, false


def test_a_planted_signal_is_detected() -> None:
    skill: Rule = lambda r, y: 0.65 if (r.random() < 0.65) == (y > 0.5) else 0.35  # noqa: E731
    got = checkpoints(_direction(skill, 250, 1))
    assert [c.days for c in got] == [60, 120, 250]
    assert got[-1].beats_baseline
    vol: Rules = {
        "r": (ROLL, lambda r, _y: float(math.exp(0.4 * r.standard_normal()))),
        "g": (VOL, lambda r, _y: float(math.exp(0.1 * r.standard_normal()))),
    }
    assert checkpoints(Record(vol, "rv", 250, 2))[-1].beats_baseline


def test_no_test_between_checkpoints_and_none_after_the_last() -> None:
    skill: Rule = lambda _r, y: 0.7 if y > 0.5 else 0.3  # noqa: E731
    assert checkpoints(_direction(skill, 59, 3)) == []
    a, b = checkpoints(_direction(skill, 60, 3)), checkpoints(_direction(skill, 119, 3))
    assert a == b  # 59 further days change nothing
    late = checkpoints(_direction(skill, 400, 3))
    assert [c.days for c in late] == [60, 120, 250]
    assert late[-1].result.n == 250


def test_every_registered_trial_raises_the_bar() -> None:
    real: Rule = lambda r, y: 0.65 if (r.random() < 0.65) == (y > 0.5) else 0.35  # noqa: E731
    few = checkpoints(_direction(real, 250, 1))[-1]
    p = few.result.p
    assert few.beats_baseline
    assert p > 0
    many = checkpoints(_direction(real, 250, 1, extra=math.ceil(0.03 / p) + 1))[-1]
    assert many.result.p == p
    assert not many.beats_baseline


def test_scores_have_known_values() -> None:
    perfect: Rule = lambda _r, y: 0.9 if y > 0.5 else 0.1  # noqa: E731
    s = next(x for x in score(_direction(perfect, 100, 5)) if x.forecaster_id == "momentum")
    assert s.brier == pytest.approx(0.01)
    assert s.log_loss == pytest.approx(-math.log(0.9))
    assert s.hit_rate == 1.0
    assert s.base_rate is not None
    assert 0.5 <= s.base_rate < 0.7
    assert [(round(p, 3), f) for p, f, _ in s.calibration] == [(0.1, 0.0), (0.9, 1.0)]
    assert sum(n for _, _, n in s.calibration) == 200


def _live(w: World, n: int) -> tuple[FrozenForecaster, FrozenForecaster]:
    """n issued sessions for the coin and the base rate, through the real ledger."""
    coin = forecaster("coin_flip", "coin_flip", "up")
    base = forecaster("base_rate", "base_rate", "up")
    for f in (coin, base):
        w.ledger.register(actor="t", forecaster=f)
    for d in DAYS[:n]:
        w.at(d, 5)
        for f in (coin, base):
            w.ledger.submit(actor="t", batch=w.batch(f, d))
    return coin, base


def _short_plan(w: World) -> None:
    w.ledger.plan = AlphaPlan(checkpoints=(Checkpoint(days=30, alpha=0.05),), lock_minutes=60,
                              approved_by="t", approved_on=DAYS[0], note="test")  # fmt: skip


def test_a_checkpoint_is_written_once_and_later_trials_cannot_change_it() -> None:
    w = World()
    _short_plan(w)
    _live(w, 31)
    w.at(DAYS[31], 5)
    resolve_due(w.ledger, w.cal, w.inputs, w.clock.now(), actor="t")
    (c,) = record_checkpoints(w.ledger, actor="t")
    (run,) = w.ledger.checkpoint_runs()
    assert (run.days, run.trials, run.tests[0].p) == (30, 2, c.result.p)
    assert (run.tests[0].first_day, run.tests[0].last_day) == (DAYS[1], DAYS[30])
    extra = forecaster("rolling_std", "rolling_std", "rv")
    w.ledger.plan = w.ledger.plan.model_copy(update={"added_versions": (extra.version,)})
    w.ledger.register(actor="t", forecaster=extra)
    assert record_checkpoints(w.ledger, actor="t") == []
    assert w.ledger.checkpoint_runs() == [run]
    again = run.model_copy(update={"trials": 3})
    with pytest.raises(ForecastRefused, match="already tested"):
        w.ledger.record_checkpoint(actor="t", run=again)
    with pytest.raises(ForecastRefused, match="planned"):
        w.ledger.record_checkpoint(actor="t", run=again.model_copy(update={"days": 31}))
    with pytest.raises(ForecastRefused, match="stale"):
        w.ledger.record_checkpoint(actor="t", run=run)


def test_a_checkpoint_waits_for_an_earlier_unresolved_session() -> None:
    w = World()
    _short_plan(w)
    _live(w, 31)
    w.at(DAYS[32], 5)

    def late_day(symbol: str, day: date, excluded: Collection[date]) -> DailySeries:
        if day == DAYS[5]:
            raise OSError("not there yet")
        return w.inputs(symbol, day, excluded)

    resolve_due(w.ledger, w.cal, late_day, w.clock.now(), actor="t")
    assert len(w.ledger.resolutions()) == 30  # enough days, but the wrong ones
    assert record_checkpoints(w.ledger, actor="t") == []
    resolve_due(w.ledger, w.cal, w.inputs, w.clock.now(), actor="t")
    (c,) = record_checkpoints(w.ledger, actor="t")
    assert c.last_day == DAYS[30]
