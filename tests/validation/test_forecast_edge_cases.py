"""Ledger races and crashes, ladder rung rules, and unequal forecast records."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta

import numpy as np
import pytest
from tests.validation.forecast_world import DAYS, SYMS, World, forecaster
from tests.validation.ladder_world import cutoffs
from tests.validation.test_forecast_scorer import CAND, COIN, Record

from kestrel_models import DailySeries
from kestrel_validation import ladder
from kestrel_validation.chain_store import MemoryObjects
from kestrel_validation.forecast_daily import missed_sessions
from kestrel_validation.forecast_intake import BatchMessage, decide_forecast
from kestrel_validation.forecast_ledger import (
    ForecastIntegrityError,
    ForecastRefused,
    Outcome,
    Resolution,
)
from kestrel_validation.forecast_scorer import checkpoints
from kestrel_validation.forecast_stats import TestResult, diebold_mariano, qlike

D = DAYS[0]


# ------------------------------------------------------------------ ledger
class Racing(MemoryObjects):
    """Runs ``first`` once, just before the next ledger entry is created."""

    first: Callable[[], object] | None = None

    def create(self, name: str, data: bytes) -> bool:
        hook, self.first = self.first, None
        if hook is not None:
            hook()
        return super().create(name, data)


@pytest.mark.parametrize("same_version", [True, False])
def test_the_loser_of_an_append_race_rechecks(*, same_version: bool) -> None:
    """Catches checks run once outside the retry loop: the loser would add a second
    batch for the same version and session. A non-conflicting loser must still land."""
    objects = Racing()
    w = World(objects=objects)
    coin = forecaster("coin_flip", "coin_flip", "up")
    roll = forecaster("rolling_std", "rolling_std", "rv")
    base = forecaster("base_rate", "base_rate", "up")
    for f in (coin, roll, base):
        w.ledger.register(actor="t", forecaster=f)
    other = w.open()
    w.at(D, 20)
    mine = w.batch(coin, D)
    theirs = mine.model_copy(update={"issued_at": w.close(D)})
    if not same_version:
        theirs = w.batch(base, D)
    objects.first = lambda: other.submit(actor="winner", batch=theirs)
    if same_version:
        with pytest.raises(ForecastRefused, match="already forecast"):
            w.ledger.submit(actor="loser", batch=mine)
        assert w.open().batches() == [theirs]
    else:
        assert w.ledger.submit(actor="loser", batch=mine).seq == 5
        assert w.open().batches() == [theirs, mine]


class Crashing(MemoryObjects):
    """The process dies instead of writing the next head checkpoint."""

    armed = False

    def put(self, name: str, data: bytes) -> None:
        if self.armed:
            self.armed = False
            raise OSError("crashed before the checkpoint")
        super().put(name, data)


def test_a_crash_before_the_checkpoint_fails_closed() -> None:
    """Catches an append that trusts the chain alone and carries on over a head the
    checkpoint never saw (which is also what a forged extra entry looks like)."""
    objects = Crashing()
    w = World(objects=objects)
    coin = forecaster("coin_flip", "coin_flip", "up")
    w.ledger.register(actor="t", forecaster=coin)
    w.at(D, 20)
    b = w.batch(coin, D)
    objects.armed = True
    with pytest.raises(OSError, match="crashed"):
        w.ledger.submit(actor="t", batch=b)
    stored = dict(objects.data)
    assert len([n for n in stored if n.startswith("forecasts/")]) == 2  # entry landed
    w.at(D, 30)
    roll = forecaster("rolling_std", "rolling_std", "rv")
    message = BatchMessage(actor="t", body=b).model_dump_json().encode()
    for ledger in (w.ledger, w.open()):
        with pytest.raises(ForecastIntegrityError, match="checkpoint"):
            ledger.register(actor="t", forecaster=roll)
        with pytest.raises(ForecastIntegrityError, match="checkpoint"):
            ledger.entries()
        with pytest.raises(ForecastIntegrityError, match="checkpoint"):
            decide_forecast(message, ledger)  # not "duplicate": stays queued
    assert objects.data == stored


def test_a_resolution_needs_the_close_and_is_written_once() -> None:
    """Catches an outcome recorded before it can be known, or later replaced."""
    w = World()
    out = Outcome(ret=0.1, rv=1.0, up=True, inside_1=None, inside_165=None)
    first = Resolution(session=D, outcomes={SYMS[0]: out}, data_hash={})
    w.clock.set(w.close(DAYS[1]) - timedelta(seconds=1))  # one more session (owner)
    with pytest.raises(ForecastRefused, match="not final"):
        w.ledger.resolve(actor="t", resolution=first)
    w.at(DAYS[1], 0)
    w.ledger.resolve(actor="t", resolution=first)
    flipped = first.model_copy(update={"outcomes": {SYMS[0]: out.model_copy(update={"up": False})}})
    with pytest.raises(ForecastRefused, match="already resolved"):
        w.ledger.resolve(actor="t", resolution=flipped)
    assert w.ledger.resolutions() == {D: first}


@pytest.mark.parametrize(("minutes", "missed"), [(30, 2), (61, 1)])
def test_missed_sessions_start_at_registration(minutes: int, missed: int) -> None:
    """Catches charging a version for sessions whose lock passed before it existed."""
    w = World()
    w.at(DAYS[1], minutes)
    w.ledger.register(actor="t", forecaster=forecaster("coin_flip", "coin_flip", "up"))
    w.at(DAYS[3], 30)  # still inside the lock of DAYS[3]
    now: datetime = w.clock.now()
    assert missed_sessions(w.ledger, w.cal, D, now) == {"coin_flip": missed}


# ------------------------------------------------------------------ ladder
LEVEL = {  # constant forecast per model: rv is 1 and every return is up
    "rolling_std": 2.0, "ewma": 1.8, "garch11": 1.5, "gjr_garch": 1.4, "egarch": 1.2,
    "coin_flip": 0.5, "base_rate": 0.6, "momentum": 0.7,
}  # fmt: skip
Compared = list[tuple[str, str, str]]  # (test, incumbent, challenger)


def _judge(
    monkeypatch: pytest.MonkeyPatch,
    rungs: tuple[tuple[str, ...], ...],
    ps: dict[str, float],
    bic: dict[str, float] | None = None,
) -> tuple[ladder.LadderReport, Compared]:
    """``judge`` with the test's p-value fixed per challenger, so only the pass rule
    is under test."""
    compared: Compared = []
    days = tuple(date(2020, 1, 1) + timedelta(i) for i in range(60))
    series = [DailySeries(s, days, (0.5,) * 60, (1.0,) * 60) for s in SYMS]
    walks = {
        m: [ladder.Walk(m, s, (LEVEL[m],) * 30, 1, 0, (bic or {}).get(m)) for s in SYMS]
        for r in rungs
        for m in r
    }
    vol = rungs[0][0] == "rolling_std"
    by_loss = {
        (qlike(v, 1.0) if vol else (v - 1) ** 2): m
        for m, v in LEVEL.items()
        if any(m in r for r in rungs)
    }

    def result(test: str, incumbent: str, challenger: str) -> TestResult:
        compared.append((test, incumbent, challenger))
        return TestResult(test, 30, 0.1, 1.0, ps[challenger])

    def dm(incumbent: list[float], challenger: list[float]) -> TestResult:
        return result("dm", by_loss[incumbent[0]], by_loss[challenger[0]])

    def cw(_y: object, small: list[list[float]], large: list[list[float]]) -> TestResult:
        name = {LEVEL[m]: m for r in rungs for m in r}
        return result("cw", name[small[0][0]], name[large[0][0]])

    monkeypatch.setattr(ladder, "diebold_mariano", dm)
    monkeypatch.setattr(ladder, "clark_west", cw)
    cut = cutoffs(30, ladder.REFIT, 60, len(SYMS), t_05=-9, t_025=-9)  # p alone decides
    return ladder.judge(rungs, walks, series, window=30, cutoffs=cut), compared


TWO = (("rolling_std",), ("gjr_garch", "egarch"))


@pytest.mark.parametrize(
    ("ps", "passed", "survivor"),
    [
        # 0.03 and 0.04 would each pass alone; sharing 5% neither does
        ({"gjr_garch": 0.03, "egarch": 0.04}, [False, False], "rolling_std"),
        ({"gjr_garch": 0.02, "egarch": 0.06}, [True, False], "gjr_garch"),
        # both pass: the lower loss survives, not the lower p
        ({"gjr_garch": 0.01, "egarch": 0.04}, [True, True], "egarch"),
    ],
)
def test_two_challengers_on_a_rung_share_alpha(
    monkeypatch: pytest.MonkeyPatch, ps: dict[str, float], passed: list[bool], survivor: str
) -> None:
    rep, _ = _judge(monkeypatch, TWO, ps)
    assert [s.passed for s in rep.steps] == passed
    assert rep.survivor == survivor


def test_a_screened_challenger_still_uses_its_share_of_alpha(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catches Holm over only the tested ones: screening would loosen the bar."""
    bic = {"rolling_std": 10.0, "gjr_garch": 20.0}
    rep, compared = _judge(monkeypatch, TWO, {"egarch": 0.03}, bic)
    assert compared == [("dm", "rolling_std", "egarch")]
    assert [s.passed for s in rep.steps] == [False, False]
    assert rep.survivor == "rolling_std"


@pytest.mark.parametrize(
    ("rungs", "parent_p", "expected"),
    [
        (
            (("rolling_std",), ("ewma",), ("garch11",)),
            0.5,
            ("dm", "rolling_std", "garch11"),
        ),
        ((("rolling_std",), ("ewma",), ("garch11",)), 0.01, ("cw", "ewma", "garch11")),
        (ladder.DIRECTION, 0.5, ("cw", "coin_flip", "momentum")),
    ],
)
def test_a_challenger_faces_the_last_survivor(
    monkeypatch: pytest.MonkeyPatch,
    rungs: tuple[tuple[str, ...], ...],
    parent_p: float,
    expected: tuple[str, str, str],
) -> None:
    """Catches comparing with the rung below even when it failed, which lets a model
    pass by beating something worse than the current best."""
    parent, child = rungs[1][0], rungs[2][0]
    rep, compared = _judge(monkeypatch, rungs, {parent: parent_p, child: 0.01})
    assert compared[-1] == expected
    assert rep.steps[-1].incumbent == expected[1]
    assert rep.survivor == child


# ------------------------------------------------------------- checkpoints
class Unequal(Record):
    """The candidate starts ``late`` days after its reference; the reference also
    misses one later day."""

    def __init__(self, n: int, late: int, gap: int | None = None) -> None:
        def skill(r: np.random.Generator, y: float) -> float:
            return 0.65 if (r.random() < 0.65) == (y > 0.5) else 0.35

        super().__init__({"c": (COIN, lambda _r, _y: 0.5), "m": (CAND, skill)}, "up", n, 4)
        self.days = sorted(self.resolutions())
        skip = None if gap is None else self.days[gap]
        self._b = [
            b
            for b in self._b
            if not (b.version == CAND.version and b.target_session < self.days[late])
            and not (b.version == COIN.version and b.target_session == skip)
        ]

    def loss(self, day: date) -> float:
        (b,) = [b for b in self.batches() if b.version == CAND.version and b.target_session == day]
        up = self.resolutions()[day].outcomes
        return sum((b.values[s]["up"] - up[s].up) ** 2 for s in SYMS) / len(SYMS)


def test_a_late_forecaster_is_tested_on_common_days_only() -> None:
    """Catches counting the reference's days (or the union) toward a checkpoint, and
    pairing the two records by position instead of by session."""
    assert checkpoints(Unequal(99, late=40)) == []  # 99 reference days, 59 common
    assert checkpoints(Unequal(100, late=40, gap=50)) == []  # the gap day does not count
    rec = Unequal(101, late=40, gap=50)  # 61 candidate days, 60 common
    (got,) = checkpoints(rec)
    common = [d for i, d in enumerate(rec.days) if i >= 40 and i != 50]
    want = diebold_mariano([0.25] * 60, [rec.loss(d) for d in common])
    assert (got.days, got.result.n) == (60, 60)
    assert got.result.mean == pytest.approx(want.mean)
    assert got.result.p == pytest.approx(want.p)
