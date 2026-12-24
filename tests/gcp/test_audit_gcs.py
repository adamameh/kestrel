"""GCS audit sink: create-only objects, linear chain under concurrent writers,
tamper and gap detection, governance checkpoint, and loud failure with a fallback
that never blocks a flatten."""

from __future__ import annotations

import io
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.api_core import exceptions as gexc
from tests.gcp.fakes import FakeObjectStore

from kestrel_core.audit import GENESIS_HASH, InMemoryAuditLog
from kestrel_core.audit_fallback import FallbackAuditLog
from kestrel_core.clock import FakeClock
from kestrel_core.errors import AuditIntegrityError, AuditUnavailable, Halted
from kestrel_core.kill_switch import GLOBAL_SCOPE, ActionKind, InMemoryKillSwitchStore, KillSwitches
from kestrel_gcp.audit_gcs import (
    GcsAuditLog,
    GcsObjectStore,
    HeadCheckpointStore,
    verify_against_checkpoint,
)


def fill(log: GcsAuditLog, n: int = 3) -> None:
    for i in range(n):
        log.append(actor="research-lead", action="tool.call", inputs={"i": i}, outcome="ok")


@pytest.fixture
def objs() -> FakeObjectStore:
    return FakeObjectStore()


@pytest.fixture
def log(objs: FakeObjectStore, clock: FakeClock) -> GcsAuditLog:
    return GcsAuditLog(objs, clock)


def test_chain_matches_in_memory_reference(log: GcsAuditLog, clock: FakeClock) -> None:
    ref = InMemoryAuditLog(clock)
    for sink in (log, ref):
        for i in range(4):
            sink.append(actor="a", action="x", inputs={"i": i, "api_key": "k"}, outcome="ok")
    assert [e.hash for e in log.entries()] == [e.hash for e in ref.entries()]
    assert log.head_hash() == ref.head_hash()
    log.verify_chain(expected_head=ref.head_hash())


def test_one_object_per_entry_named_by_seq(log: GcsAuditLog, objs: FakeObjectStore) -> None:
    fill(log)
    assert sorted(objs.objects) == [f"entries/{i:012d}.json" for i in (1, 2, 3)]


def test_secrets_redacted_before_storage(log: GcsAuditLog, objs: FakeObjectStore) -> None:
    log.append(actor="a", action="x", inputs={"Authorization": "Bearer abc"}, outcome="ok")
    assert b"Bearer abc" not in b"".join(objs.objects.values())


def test_no_mutating_api(log: GcsAuditLog) -> None:
    for name in ("delete", "remove", "update", "truncate", "put", "clear", "pop"):
        assert not hasattr(log, name)


def test_never_overwrites_an_existing_entry(log: GcsAuditLog, objs: FakeObjectStore) -> None:
    fill(log, 2)
    before = dict(objs.objects)
    stale = GcsAuditLog(objs, FakeClock(log.entries()[0].timestamp))
    stale._head = (0, GENESIS_HASH)  # a writer with a stale view of the head
    stale.append(actor="b", action="x", inputs={}, outcome="ok")
    for name, data in before.items():
        assert objs.objects[name] == data
    assert len(objs.objects) == 3
    log.verify_chain()


def test_new_instance_discovers_head_and_continues(objs: FakeObjectStore, clock: FakeClock) -> None:
    first = GcsAuditLog(objs, clock)
    fill(first, 37)
    second = GcsAuditLog(objs, clock)
    assert second.head_hash() == first.head_hash()
    second.append(actor="a", action="x", inputs={}, outcome="ok")
    assert len(second.entries()) == 38
    second.verify_chain()


def test_concurrent_writers_keep_one_linear_chain(objs: FakeObjectStore, clock: FakeClock) -> None:
    writers = [GcsAuditLog(objs, clock) for _ in range(8)]
    barrier = threading.Barrier(8, timeout=5)

    def run(w: GcsAuditLog) -> None:
        barrier.wait()
        for i in range(5):
            w.append(actor="a", action="x", inputs={"i": i}, outcome="ok")

    threads = [threading.Thread(target=run, args=(w,)) for w in writers]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert len(writers[0].entries()) == 40
    writers[0].verify_chain()


def test_own_landed_write_is_not_duplicated(log: GcsAuditLog, objs: FakeObjectStore) -> None:
    """A create that timed out but landed: the retry sees identical bytes and stops."""
    real_create = objs.create
    calls = {"n": 0}

    def flaky(name: str, data: bytes) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            real_create(name, data)
            return False  # looks like a precondition failure to the caller
        return real_create(name, data)

    objs.create = flaky  # type: ignore[method-assign]
    log.append(actor="a", action="x", inputs={}, outcome="ok")
    assert len(log.entries()) == 1


def test_tampered_object_fails_verify(log: GcsAuditLog, objs: FakeObjectStore) -> None:
    fill(log)
    name = "entries/000000000002.json"
    d = json.loads(objs.objects[name])
    d["outcome"] = "denied"
    objs.objects[name] = json.dumps(d).encode()
    with pytest.raises(AuditIntegrityError, match="content hash"):
        log.verify_chain()


def test_missing_middle_object_is_detected(log: GcsAuditLog, objs: FakeObjectStore) -> None:
    fill(log, 5)
    del objs.objects["entries/000000000003.json"]
    with pytest.raises(AuditIntegrityError):
        log.verify_chain()


def test_object_with_wrong_seq_is_detected(log: GcsAuditLog, objs: FakeObjectStore) -> None:
    fill(log, 2)
    objs.objects["entries/000000000002.json"] = objs.objects["entries/000000000001.json"]
    with pytest.raises(AuditIntegrityError):
        log.verify_chain()


def test_prefixes_are_isolated(objs: FakeObjectStore, clock: FakeClock) -> None:
    main = GcsAuditLog(objs, clock)
    smoke = GcsAuditLog(objs, clock, prefix="smoke/run1/")
    fill(main, 2)
    fill(smoke, 1)
    assert len(main.entries()) == 2
    assert len(smoke.entries()) == 1
    with pytest.raises(ValueError, match="prefix"):
        GcsAuditLog(objs, clock, prefix="no-slash")


# ---------------------------------------------------------------- checkpoint


def test_checkpoint_detects_tail_truncation(
    log: GcsAuditLog, objs: FakeObjectStore, clock: FakeClock
) -> None:
    fill(log, 4)
    cps = HeadCheckpointStore(FakeObjectStore(), "entries/")
    seq, head = verify_against_checkpoint(log, cps.read())
    cps.write(seq, head, clock.now())
    del objs.objects["entries/000000000004.json"]  # retention would forbid this
    fresh = GcsAuditLog(objs, clock)
    fresh.verify_chain()  # internally consistent: the known limitation
    with pytest.raises(AuditIntegrityError, match="checkpoint"):
        verify_against_checkpoint(fresh, cps.read())


def test_checkpoint_detects_rewritten_history(
    log: GcsAuditLog, objs: FakeObjectStore, clock: FakeClock
) -> None:
    fill(log, 3)
    cps = HeadCheckpointStore(FakeObjectStore(), "entries/")
    cps.write(*verify_against_checkpoint(log, None), clock.now())
    # attacker rebuilds a whole valid chain with different content
    objs.objects.clear()
    forged = GcsAuditLog(objs, clock)
    for i in range(3):
        forged.append(actor="a", action="x", inputs={"forged": i}, outcome="ok")
    with pytest.raises(AuditIntegrityError, match="checkpoint"):
        verify_against_checkpoint(forged, cps.read())


def test_checkpoint_roundtrip(clock: FakeClock) -> None:
    cps = HeadCheckpointStore(FakeObjectStore(), "entries/")
    assert cps.read() is None
    cps.write(7, "a" * 64, clock.now())
    cp = cps.read()
    assert cp is not None
    assert (cp.seq, cp.hash) == (7, "a" * 64)


def test_checkpoints_are_numbered_create_only_objects(clock: FakeClock) -> None:
    store = FakeObjectStore()
    cps = HeadCheckpointStore(store, "entries/")
    cps.write(3, "a" * 64, clock.now())
    first = dict(store.objects)
    cps.write(9, "b" * 64, clock.now())
    cps.write(9, "b" * 64, clock.now())  # nothing new: no third object
    names = [f"heads/audit/entries/{n:012d}.json" for n in (1, 2)]
    assert sorted(store.objects) == names
    assert store.objects[names[0]] == first[names[0]]
    newest = cps.read()
    assert newest is not None
    assert newest.seq == 9
    for seq, h in ((9, "c" * 64), (5, "a" * 64)):  # another hash, or going back
        with pytest.raises(AuditIntegrityError, match="not after"):
            cps.write(seq, h, clock.now())
    store.objects[f"heads/audit/entries/{3:012d}.json"] = first[names[0]]
    with pytest.raises(AuditIntegrityError, match="goes back"):
        cps.read()


def test_the_two_audit_chains_never_share_a_checkpoint(
    objs: FakeObjectStore, clock: FakeClock
) -> None:
    """Before F03 both used one head.json: checkpointing one broke the other's check."""
    store = FakeObjectStore()
    logs = {p: GcsAuditLog(objs, clock, prefix=p) for p in ("entries/", "governance/")}
    fill(logs["entries/"], 2)
    fill(logs["governance/"], 5)
    for p, chain in logs.items():
        HeadCheckpointStore(store, p).write(*verify_against_checkpoint(chain, None), clock.now())
    for p, n in (("entries/", 2), ("governance/", 5)):
        cp = HeadCheckpointStore(store, p).read()
        assert cp is not None
        assert cp.seq == n
        verify_against_checkpoint(logs[p], cp)
    with pytest.raises(ValueError, match="prefix"):
        HeadCheckpointStore(store, "a/b/")


def test_a_racing_checkpoint_is_refused_and_a_landed_one_counts(clock: FakeClock) -> None:
    store = FakeObjectStore()
    a, b = HeadCheckpointStore(store, "entries/"), HeadCheckpointStore(store, "entries/")

    def a_writes_first(seq: int, h: str) -> None:
        def go(_name: str) -> None:
            store.before_create = None
            a.write(seq, h, clock.now())

        store.before_create = go

    a_writes_first(4, "a" * 64)
    b.write(4, "a" * 64, clock.now())  # the same checkpoint: fine
    a_writes_first(6, "b" * 64)
    with pytest.raises(AuditIntegrityError, match="another run"):
        b.write(5, "c" * 64, clock.now())


# ---------------------------------------------------------------- loud failure


@pytest.fixture
def broken(
    objs: FakeObjectStore, clock: FakeClock, tmp_path: Path
) -> tuple[FallbackAuditLog, Path, io.StringIO]:
    objs.fail = ConnectionError("gcs down")
    err = io.StringIO()
    path = tmp_path / "audit-fallback.jsonl"
    return FallbackAuditLog(GcsAuditLog(objs, clock), path, stream=err), path, err


def test_sink_failure_goes_to_fallback_file_and_stderr(
    broken: tuple[FallbackAuditLog, Path, io.StringIO],
) -> None:
    log, path, err = broken
    with pytest.raises(AuditUnavailable):
        log.append(
            actor="research-lead",
            action="tool.call",
            inputs={"run_id": "r1", "body": "private text", "api_key": "k"},
            outcome="ok",
        )
    rec = json.loads(path.read_text().strip())
    assert rec["actor"] == "research-lead"
    assert rec["action"] == "tool.call"
    assert rec["run_id"] == "r1"
    assert rec["error_type"] == "ConnectionError"
    assert "AUDIT SINK FAILURE" in err.getvalue()
    for out in (path.read_text(), err.getvalue()):
        assert "private text" not in out  # inputs are never copied to the fallback
        assert "gcs down" not in out  # nor the error message


def test_fallback_file_failure_still_reaches_stderr(
    objs: FakeObjectStore, clock: FakeClock, tmp_path: Path
) -> None:
    objs.fail = ConnectionError("gcs down")
    blocker = tmp_path / "file"
    blocker.write_text("")
    err = io.StringIO()
    log = FallbackAuditLog(GcsAuditLog(objs, clock), blocker / "sub" / "f.jsonl", stream=err)
    with pytest.raises(AuditUnavailable):
        log.append(actor="a", action="x", inputs={}, outcome="ok")
    assert "AUDIT FALLBACK FILE FAILED" in err.getvalue()
    assert "AUDIT SINK FAILURE" in err.getvalue()


@pytest.mark.parametrize("kind", [ActionKind.FLATTEN, ActionKind.REDUCE_RISK])
def test_sink_failure_never_blocks_flatten(
    broken: tuple[FallbackAuditLog, Path, io.StringIO], kind: ActionKind
) -> None:
    log, path, _ = broken
    ks = KillSwitches(InMemoryKillSwitchStore({GLOBAL_SCOPE: True}), log)
    ks.guard(kind, team="trading", actor="executor")  # halted AND audit down: still allowed
    assert json.loads(path.read_text().strip())["action"] == "kill_switch.guard"


@pytest.mark.parametrize(
    "kind", [ActionKind.ENTRY, ActionKind.INCREASE_RISK, ActionKind.AGENT_ACTION]
)
def test_sink_failure_blocks_risk_adding_actions(
    broken: tuple[FallbackAuditLog, Path, io.StringIO], kind: ActionKind
) -> None:
    log, _, _ = broken
    ks = KillSwitches(InMemoryKillSwitchStore({GLOBAL_SCOPE: False, "trading": False}), log)
    with pytest.raises((AuditUnavailable, Halted)):
        ks.guard(kind, team="trading", actor="executor")


class _Blob:
    def __init__(self, stored: bytes | None, error: str) -> None:
        self.stored, self.error = stored, error

    def upload_from_string(self, *_a: object, **kw: object) -> None:
        assert kw["if_generation_match"] == 0
        cls: Any = getattr(gexc, self.error)
        raise cls("probe")

    def download_as_bytes(self, **_k: object) -> bytes:
        if self.stored is None:
            cls: Any = gexc.NotFound
            raise cls("probe")
        return self.stored


def _store(stored: bytes | None, error: str) -> GcsObjectStore:
    bucket: Any = SimpleNamespace(blob=lambda _name: _Blob(stored, error))
    return GcsObjectStore(bucket)


@pytest.mark.parametrize("error", ["PreconditionFailed", "Forbidden"])
def test_creating_an_object_that_exists_is_false_whatever_google_calls_it(error: str) -> None:
    """A create-only account may get 403 (it cannot replace) instead of 412."""
    assert _store(b"first", error).create("x", b"second") is False


def test_a_real_permission_error_on_create_is_raised() -> None:
    with pytest.raises(gexc.Forbidden):
        _store(None, "Forbidden").create("x", b"data")
