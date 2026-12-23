"""F47: a crash between entry and checkpoint is repairable, and nothing else is."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from tests.validation.forecast_world import DAYS, World, forecaster

from kestrel_core.audit import InMemoryAuditLog
from kestrel_validation.chain_store import AppendOnlyAnchor, MemoryObjects
from kestrel_validation.forecast_ledger import (
    ForecastIntegrityError,
    ForecastLedger,
    ForecastRefused,
    forecast_store,
)
from kestrel_validation.forecast_repair import inspect_ledger, repair_checkpoint

HEADS = "heads/"
NOW = datetime(2027, 1, 4, tzinfo=UTC)


class CrashError(RuntimeError):
    pass


class CrashingAnchor(AppendOnlyAnchor):
    crash = False

    def write(self, seq: int, head: str, at: datetime) -> None:
        if self.crash:
            raise CrashError
        super().write(seq, head, at)


class ChainWorld(World):
    """The forecast world on the official, append-only checkpoint."""

    def open(self) -> ForecastLedger:
        self.anchor = CrashingAnchor(self.objects, HEADS)
        led = super().open()
        led._anchor = self.anchor
        return led

    def state(self) -> Any:
        return inspect_ledger(forecast_store(self.objects), AppendOnlyAnchor(self.objects, HEADS))

    def repair(self, seq: int, h: str) -> Any:
        return repair_checkpoint(
            forecast_store(self.objects), AppendOnlyAnchor(self.objects, HEADS),
            seq=seq, entry_hash=h, actor="owner", audit=self.audit, clock=self.clock,
        )  # fmt: skip


@pytest.fixture
def w() -> ChainWorld:
    w = ChainWorld()
    w.ledger.register(actor="t", forecaster=forecaster("coin_flip", "coin_flip", "up"))
    return w


def crash_on_next_append(w: ChainWorld) -> None:
    w.anchor.crash = True
    with pytest.raises(CrashError):
        w.ledger.register(actor="t", forecaster=forecaster("base_rate", "base_rate", "up"))
    w.anchor.crash = False


def test_crash_closes_the_ledger_and_repair_reopens_it(w: ChainWorld) -> None:
    assert w.state().status == "ok"
    crash_on_next_append(w)
    with pytest.raises(ForecastIntegrityError):
        w.open().entries()
    before = dict(w.objects.data)
    s = w.state()
    assert (s.status, s.entries, s.checkpoint) == ("checkpoint_missing", 2, 1)
    assert w.objects.data == before  # looking changes nothing

    assert w.repair(2, s.head).status == "ok"
    new = set(w.objects.data) - set(before)
    assert new == {f"{HEADS}{2:012d}.json"}  # one new checkpoint
    assert {k: w.objects.data[k] for k in before} == before  # nothing old was touched
    assert w.audit.entries()[-1].action == "forecast_ledger.repair"

    led = w.open()  # and forecasting goes on
    f = next(iter(led.versions().values()))
    w.at(DAYS[0], 20)
    led.submit(actor="t", batch=w.batch(f, DAYS[0]))
    assert len(led.entries()) == 3


def test_a_crash_on_the_very_first_entry_is_repairable() -> None:
    w = ChainWorld()
    crash_on_next_append(w)
    s = w.state()
    assert (s.status, s.checkpoint) == ("checkpoint_missing", 0)
    assert w.repair(1, s.head).status == "ok"


def test_repair_refuses_the_wrong_entry_and_a_healthy_ledger(w: ChainWorld) -> None:
    head = w.state().head
    with pytest.raises(ForecastRefused, match="nothing to repair"):
        w.repair(1, head)
    crash_on_next_append(w)
    before = dict(w.objects.data)
    s = w.state()
    for seq, h in ((2, "0" * 64), (1, s.head), (3, s.head)):
        with pytest.raises(ForecastRefused, match="named entry"):
            w.repair(seq, h)
    assert w.objects.data == before
    assert sum("refused" in e.outcome for e in w.audit.entries()) == 4


def test_repair_refuses_two_missing_checkpoints_tampering_and_truncation(w: ChainWorld) -> None:
    crash_on_next_append(w)
    head = w.state().head
    good = dict(w.objects.data)

    del w.objects.data[f"{HEADS}{1:012d}.json"]  # two entries, no checkpoint
    assert w.state().status == "broken"
    with pytest.raises(ForecastRefused):
        w.repair(2, head)

    w.objects.data = dict(good)
    k = f"forecasts/{2:012d}.json"
    w.objects.data[k] = good[k].replace(b'"actor":"t"', b'"actor":"x"')
    assert w.state().status == "broken"
    with pytest.raises(ForecastRefused):
        w.repair(2, head)

    w.objects.data = dict(good)
    for n in (1, 2):
        del w.objects.data[f"forecasts/{n:012d}.json"]
    assert w.state().status == "broken"  # checkpoint ahead of the chain


def test_no_audit_no_repair(w: ChainWorld) -> None:
    crash_on_next_append(w)
    s, before = w.state(), dict(w.objects.data)

    class Down(InMemoryAuditLog):
        def append(self, **_k: Any) -> Any:
            raise OSError("audit down")

    w.audit = Down(w.clock)
    with pytest.raises(OSError, match="audit down"):
        w.repair(2, s.head)
    assert w.objects.data == before


def test_append_only_anchor_never_overwrites_or_skips() -> None:
    o = MemoryObjects()
    a = AppendOnlyAnchor(o, HEADS)
    assert a.position() is None
    with pytest.raises(ValueError, match="gap"):
        a.write(2, "b" * 64, NOW)
    for n in range(1, 12):
        a.write(n, f"{n:064x}", NOW)
        assert a.position() == (n, f"{n:064x}")
    assert AppendOnlyAnchor(o, HEADS).position() == (11, f"{11:064x}")  # fresh process
    a.write(11, f"{11:064x}", NOW)  # a retry that already landed
    with pytest.raises(ValueError, match="another hash"):
        a.write(11, "f" * 64, NOW)
    o.data[f"{HEADS}{11:012d}.json"] = b'{"seq": 10, "hash": "x"}'
    with pytest.raises(ValueError, match="holds seq"):
        AppendOnlyAnchor(o, HEADS).position()


def test_repairing_an_interrupted_void_names_its_date_in_the_audit_log(
    w: ChainWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The crash comes before the void's own audit record; the owner's rule still holds."""
    f = next(iter(w.ledger.versions().values()))
    w.at(DAYS[2], 20)
    w.ledger.submit(actor="t", batch=w.batch(f, DAYS[2]))
    w.at(DAYS[4], 20)
    w.learn(DAYS[4], DAYS[3])

    def dies(*_a: Any, **_kw: Any) -> Any:
        raise CrashError

    with monkeypatch.context() as m:
        m.setattr(InMemoryAuditLog, "append", dies)
        with pytest.raises(CrashError):
            w.ledger.record_void(actor="t", session=DAYS[3])
    s = w.state()
    assert w.repair(s.entries, s.head).status == "ok"
    e = w.audit.entries()[-1]
    assert (e.action, e.inputs["kind"], e.inputs["session"]) == (
        "forecast_ledger.repair", "void", str(DAYS[3]))  # fmt: skip
    assert w.open().voided() == {DAYS[3]}
