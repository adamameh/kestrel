"""Overlapping runs, and a job that dies between any two writes: a rerun converges, with no
duplicate entry, no lost alert and nothing filled in after the fact."""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from scripts import forecast_cloud as job
from scripts import forecast_govern
from tests.validation import test_forecast_cloud as h
from tests.validation.forecast_cloud_history import after, official_day, restore, save, steps

from kestrel_gcp.submissions_pubsub import drain
from kestrel_lake import forward
from kestrel_lake.snapshot import fetch_snapshot, read_manifest
from kestrel_validation import forecast_ledger
from kestrel_validation.chain_store import AppendOnlyAnchor
from kestrel_validation.forecast_data import ForwardInputs
from kestrel_validation.forecast_ledger import forecast_store
from kestrel_validation.forecast_repair import inspect_ledger

c = h.c  # the fixture
D1, D2, D3, D4, D5 = h.D1, h.D2, h.D3, h.D4, date(2026, 12, 28)
pytestmark = pytest.mark.slow  # every write of every pass, killed and rerun


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """A torn append is real here; the ledger need not sleep before saying so."""
    monkeypatch.setattr(forecast_ledger, "HEAD_WAITS_S", ())


class Killed(BaseException):
    """Not an Exception: no handler in a job may swallow it, as none survives a kill."""


class Queue:
    """Forgets a message only when it is acknowledged; a second ack is harmless, as on
    Pub/Sub."""

    def __init__(self, messages: list[bytes], after_pull: Callable[[], None]) -> None:
        self.messages, self.after_pull = messages, after_pull
        self.out: dict[str, bytes] = {}

    def pull(self, *, request: dict[str, Any], timeout: float) -> Any:  # noqa: ARG002
        new = [m for m in self.messages if m not in self.out.values()]
        got = {f"a{len(self.out) + i}": m for i, m in enumerate(new[: request["max_messages"]])}
        self.out |= got
        self.after_pull()
        return SimpleNamespace(received_messages=[
            SimpleNamespace(ack_id=k, message=SimpleNamespace(data=m)) for k, m in got.items()
        ])  # fmt: skip

    def acknowledge(self, *, request: dict[str, Any]) -> None:
        for k in request["ack_ids"]:
            if self.out[k] in self.messages:
                self.messages.remove(self.out[k])

    def modify_ack_deadline(self, *, request: dict[str, Any]) -> None:
        pass


def _before_batches(cloud: h.Cloud) -> None:
    after(cloud, 1)
    steps(cloud, D2, (20, "ingest"), (23, "govern"), (26, "forecast"))
    cloud.at(D2, 33)


def _before_missed(cloud: h.Cloud) -> None:
    after(cloud, 1)
    steps(cloud, D2, (20, "ingest"), (23, "govern"))
    cloud.at(D2, 63)


def _before_resolution(cloud: h.Cloud) -> None:
    after(cloud, 3)
    steps(cloud, D4, (20, "ingest"))
    cloud.at(D4, 23)


def _before_void(cloud: h.Cloud) -> None:
    after(cloud, 3)
    del cloud.alpaca.sessions[D4]
    cloud.alpaca.bar_days = lambda d: d.weekday() < 5 and d != D4
    official_day(cloud, D4)
    steps(cloud, D5, (20, "ingest"))
    cloud.at(D5, 23)


SCENARIOS: dict[str, tuple[Callable[[h.Cloud], None], list[str]]] = {
    "batch": (_before_batches, []),
    "missed": (_before_missed, ["missed"]),
    "resolution": (_before_resolution, []),
    "void": (_before_void, ["void"]),
}


def _tolerant(cloud: h.Cloud, after_pull: Callable[[], None] = lambda: None) -> Any:
    return lambda decide: drain(Queue(cloud.queue, after_pull), "s", decide).stopped


def _content(cloud: h.Cloud) -> list[tuple[str, dict[str, Any]]]:
    return [(e.kind, e.body) for e in cloud.entries()]


def _later(cloud: h.Cloud, seconds: int = 1) -> None:
    cloud.clock.advance(timedelta(seconds=seconds))


# ------------------------------------------------------------------ overlapping runs
@pytest.mark.parametrize(("name", "at"), [*((n, "write") for n in SCENARIOS), ("batch", "pull")])
def test_a_second_governance_pass_inside_the_first_duplicates_nothing(
    c: h.Cloud,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    at: str,
) -> None:
    """The second pass runs after the first has read the ledger, just before its write (or
    just after it pulled the queue), so the first must notice it lost the race."""
    build, expected = SCENARIOS[name]
    build(c)
    start, before = save(c), _content(c)
    monkeypatch.setattr(c, "drain", _tolerant(c))
    assert c.run("govern") == 0
    alone = _content(c)
    assert len(alone) > len(before)  # the pass really had something to write

    restore(c, start)
    capsys.readouterr()
    ran: list[int] = []

    def second() -> None:
        if ran:
            return
        ran.append(0)
        _later(c)
        assert c.run("govern") == 0
        _later(c)

    if at == "pull":
        monkeypatch.setattr(c, "drain", _tolerant(c, second))
    else:
        real = c.ledger.create

        def create(key: str, data: bytes) -> bool:
            if key.startswith("forecasts/") and json.loads(data)["kind"] == name:
                second()
            return real(key, data)

        monkeypatch.setattr(c.ledger, "create", create)
    assert c.run("govern") == 0
    assert ran
    assert _content(c) == alone
    assert h.alerts(capsys) == expected
    assert c.queue == []
    voids = [e for e in c.audit.entries() if e.action == "forecast_ledger.void"]
    assert [e.outcome for e in voids if e.outcome == "recorded"] == ["recorded"] * (name == "void")


@pytest.mark.parametrize("at", ["calendar", "file", "manifest"])
def test_two_ingests_sealing_the_same_day_leave_one_complete_snapshot(
    c: h.Cloud, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, at: str
) -> None:
    after(c, 1)
    real = c.forward.create
    ran: list[bytes] = []
    names = {
        "calendar": lambda n: n == f"snapshots/calendar-{D2}.json",
        "file": lambda n: n.startswith(f"snapshots/{D2}/"),
        "manifest": lambda n: n == f"snapshots/{D2}.json",
    }

    def create(name: str, data: bytes) -> bool:
        if not ran and names[at](name):
            ran.append(b"started")
            _later(c)
            with monkeypatch.context() as m:  # the other execution has its own disk
                m.setattr(job, "FORWARD_ROOT", tmp_path / "other")
                m.setattr(forward, "FORWARD_ROOT", tmp_path / "other")
                assert job.main(["ingest"]) == 0
            ran.append(c.forward.data[f"snapshots/{D2}.json"])
            _later(c)
        return real(name, data)

    monkeypatch.setattr(c.forward, "create", create)
    c.at(D2, 20)
    assert c.run("ingest") == 0
    assert c.forward.data[f"snapshots/{D2}.json"] == ran[1]  # the first seal won, unchanged
    m = read_manifest(c.forward, D2)
    assert m is not None
    fetch_snapshot(c.forward, m, tmp_path / "check")  # every file matches its hash
    assert ForwardInputs(tmp_path / "check").history("QQQ", D2).days == (D2,)


@pytest.mark.parametrize("during", ["mark", "send"])
def test_a_second_digest_at_the_same_time_posts_nothing_more(
    c: h.Cloud, monkeypatch: pytest.MonkeyPatch, during: str
) -> None:
    after(c, 0)
    steps(c, D1, (20, "ingest"), (63, "govern"))
    ran: list[int] = []

    def second() -> None:
        if not ran:
            ran.append(0)
            assert job.main(["digest"]) == 0

    mark, send = c.forward.create, c.send

    def create(name: str, data: bytes) -> bool:
        if during == "mark" and name.startswith("digest_sent/"):
            second()
        return mark(name, data)

    def slow_send(payload: Any) -> None:
        if during == "send":
            second()
        send(payload)

    monkeypatch.setattr(c.forward, "create", create)
    monkeypatch.setattr(c, "send", slow_send)
    assert c.run("digest") == 0
    assert ran
    assert len(c.posts) == 1


# ------------------------------------------------------------------ a job that dies
class Fuse:
    """Lets ``writes`` writes through, then the process is dead: every later one fails."""

    def __init__(self, writes: int) -> None:
        self.left, self.blown = writes, False

    def on(self, real: Callable[..., Any]) -> Callable[..., Any]:
        def call(*a: Any, **k: Any) -> Any:
            if self.left == 0:
                self.blown = True
                raise Killed
            self.left -= 1
            return real(*a, **k)

        return call


def _arm(m: pytest.MonkeyPatch, cloud: h.Cloud, fuse: Fuse) -> None:
    def killable(decide: Any) -> str | None:
        q = Queue(cloud.queue, lambda: None)
        m.setattr(q, "acknowledge", fuse.on(q.acknowledge))
        return drain(q, "s", decide).stopped

    for obj, attr in ((cloud.forward, "create"), (cloud.ledger, "create"), (cloud, "send"),
                      (job, "alert")):  # fmt: skip
        m.setattr(obj, attr, fuse.on(getattr(obj, attr)))
    audit = cloud.audit
    proxy = SimpleNamespace(append=fuse.on(audit.append), entries=audit.entries)
    m.setattr(cloud, "audit", proxy)
    m.setattr(cloud, "drain", killable)


def _repair_if_torn(cloud: h.Cloud) -> bool:
    """A kill between an entry and its checkpoint closes the ledger until the owner acts."""
    s = inspect_ledger(forecast_store(cloud.ledger),
                       AppendOnlyAnchor(cloud.ledger, forecast_govern.HEADS))  # fmt: skip
    if s.status == "ok":
        return False
    assert s.status == "checkpoint_missing"
    assert cloud.run("govern") == 1  # fail closed until then
    assert cloud.run("repair", "--seq", str(s.entries), "--hash", str(s.head)) == 0
    return True


@pytest.mark.parametrize("name", list(SCENARIOS))
def test_a_governance_pass_killed_before_any_write_converges_on_rerun(
    c: h.Cloud,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
) -> None:
    build, expected = SCENARIOS[name]
    build(c)
    start = save(c)
    assert c.run("govern") == 0
    want, files = _content(c), set(c.forward.data)

    n, torn = 0, 0
    while True:
        restore(c, start)
        capsys.readouterr()
        fuse = Fuse(n)
        with monkeypatch.context() as m:
            _arm(m, c, fuse)
            with contextlib.suppress(Killed):
                c.run("govern")
        if not fuse.blown:
            break
        _later(c, 60)
        torn += _repair_if_torn(c)
        assert c.run("govern") == 0, n
        _later(c, 60)
        assert c.run("govern") == 0, n  # and once more changes nothing
        assert _content(c) == want, n
        extra = set(c.forward.data) - files  # a torn ledger is noted as the day's reason
        assert files <= set(c.forward.data), n
        assert all(k.endswith("/stopped.json") for k in extra), n
        assert not extra or torn, n
        assert c.queue == [], n
        seen = h.alerts(capsys)
        assert set(expected) <= set(seen), (n, seen)  # repeated is fine, lost is not
        assert set(seen) <= {*expected, "job_failed", "chain_broken"}, (n, seen)
        n += 1
    assert n >= 3, n  # the sweep really killed something
    assert torn >= 1  # including a kill between an entry and its checkpoint


def test_an_ingest_killed_before_any_write_seals_the_same_data_on_rerun(
    c: h.Cloud, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    after(c, 1)
    c.at(D2, 20)
    start = save(c)

    def sealed(where: str) -> str:
        m = read_manifest(c.forward, D2)
        assert m is not None
        fetch_snapshot(c.forward, m, tmp_path / where)
        return ForwardInputs(tmp_path / where).history("QQQ", D2).data_hash()

    assert c.run("ingest") == 0
    want, n = sealed("base"), 0
    while True:
        restore(c, start)
        fuse = Fuse(n)
        with monkeypatch.context() as m:
            m.setattr(c.forward, "create", fuse.on(c.forward.create))
            m.setattr(job, "alert", fuse.on(job.alert))
            with contextlib.suppress(Killed):
                c.run("ingest")
        if not fuse.blown:
            break
        assert read_manifest(c.forward, D2) is None, n  # never sealed half
        _later(c, 60)
        assert c.run("ingest") == 0, n
        assert sealed(f"n{n}") == want, n
        assert c.ledger.data == start.ledger, n
        n += 1
    assert n >= 3, n


def test_a_digest_killed_around_its_two_writes_never_posts_twice(
    c: h.Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Marked before sending (by design): a kill between the two costs that day's post."""
    after(c, 0)
    steps(c, D1, (20, "ingest"), (63, "govern"))
    start = save(c)
    posts = []
    for n in range(2):
        restore(c, start)
        fuse = Fuse(n)
        with monkeypatch.context() as m:
            m.setattr(c.forward, "create", fuse.on(c.forward.create))
            m.setattr(c, "send", fuse.on(c.send))
            with pytest.raises(Killed):
                job.main(["digest"])
        assert c.run("digest") == 0
        assert c.run("digest") == 0
        posts.append(len(c.posts))
    assert posts == [1, 0]


def test_a_run_killed_before_the_halt_alert_is_sent_sends_it_on_the_next_run(
    c: h.Cloud, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    after(c, 2)
    c.flags.set("forecasting", True)
    steps(c, D3, (20, "ingest"))
    capsys.readouterr()

    def dies(kind: str, message: str) -> None:  # noqa: ARG001
        raise Killed

    c.at(D3, 23)
    with monkeypatch.context() as m:
        m.setattr(job, "alert", dies)
        with pytest.raises(Killed):
            c.run("govern")
    assert h.alerts(capsys) == []
    for minutes in (33, 43):
        c.at(D3, minutes)
        c.run("govern")
    assert h.alerts(capsys) == ["halted"]  # sent, and only once


def test_a_halt_set_after_the_lock_does_not_explain_a_late_day(c: h.Cloud) -> None:
    """The forecasts arrived in time but governance was not running; the switch came later."""
    after(c, 1)
    steps(c, D2, (20, "ingest"), (23, "govern"), (26, "forecast"))
    assert len(c.queue) == 2
    c.flags.set("forecasting", True)
    c.at(D2, 63)
    c.run("govern")
    assert [(m["data_session"], m["reason"]) for m in c.of("missed")] == [(str(D2), "late")]
    assert str(D2) not in {b["data_session"] for b in c.of("batch")}
