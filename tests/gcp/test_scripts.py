"""Operator scripts: seeding never un-halts, resume is deliberate and audited,
halt always lands, checkpoint refuses to record a broken chain."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pytest
from scripts.audit_checkpoint import checkpoint
from scripts.kill_switch import run
from scripts.seed_kill_switches import seed
from tests.gcp.fakes import FakeDocStore, FakeObjectStore

from kestrel_core.audit import InMemoryAuditLog
from kestrel_core.audit_fallback import FallbackAuditLog
from kestrel_core.clock import FakeClock
from kestrel_gcp.audit_gcs import GcsAuditLog, HeadCheckpointStore
from kestrel_gcp.stores import DEFAULT_TEAMS, FirestoreKillSwitchStore

NOW = datetime(2026, 12, 21, 15, tzinfo=UTC)


def lines() -> tuple[list[str], Callable[[str], object]]:
    buf: list[str] = []
    return buf, buf.append


def test_seed_dry_run_writes_nothing() -> None:
    docs = FakeDocStore()
    out, put = lines()
    seed(docs, DEFAULT_TEAMS, apply=False, actor="t", now=NOW, out=put)
    assert all(docs.snapshot(f"kill_switches/{s}")[1] is None for s in ("global", *DEFAULT_TEAMS))
    assert len(out) == 1 + len(DEFAULT_TEAMS)


def test_seed_creates_explicit_false_for_global_and_every_team() -> None:
    docs = FakeDocStore()
    _, put = lines()
    seed(docs, DEFAULT_TEAMS, apply=True, actor="t", now=NOW, out=put)
    for s in ("global", *DEFAULT_TEAMS):
        doc = docs.snapshot(f"kill_switches/{s}")[1]
        assert doc is not None
        assert doc["halted"] is False


def test_seed_never_changes_an_existing_doc() -> None:
    docs = FakeDocStore()
    docs.raw_put("kill_switches/trading", {"halted": True})
    docs.raw_put("kill_switches/global", {"halted": "garbage"})
    out, put = lines()
    seed(docs, DEFAULT_TEAMS, apply=True, actor="t", now=NOW, out=put)
    assert docs.snapshot("kill_switches/trading")[1] == {"halted": True}
    assert docs.snapshot("kill_switches/global")[1] == {"halted": "garbage"}
    assert any("trading: exists" in line for line in out)


def _store(docs: FakeDocStore) -> FirestoreKillSwitchStore:
    return FirestoreKillSwitchStore(docs, now=lambda: NOW, actor="owner")


def test_status_reads_fail_closed() -> None:
    docs = FakeDocStore()
    docs.raw_put("kill_switches/global", {"halted": False})
    docs.raw_put("kill_switches/web", {"halted": "no"})
    out, put = lines()
    run(_store(docs), None, "status", None, reason="", yes=False, out=put)
    assert "global: running" in out
    assert "web: HALTED (missing or malformed doc)" in out
    assert "research: HALTED (missing or malformed doc)" in out


def test_resume_requires_yes_and_audit(clock: FakeClock) -> None:
    docs = FakeDocStore()
    docs.raw_put("kill_switches/trading", {"halted": True})
    _, put = lines()
    audit = InMemoryAuditLog(clock)
    assert run(_store(docs), audit, "resume", "trading", reason="r", yes=False, out=put) == 2
    assert run(_store(docs), None, "resume", "trading", reason="r", yes=True, out=put) == 2
    assert docs.snapshot("kill_switches/trading")[1] == {"halted": True}
    assert run(_store(docs), audit, "resume", "trading", reason="r", yes=True, out=put) == 0
    assert [e.action for e in audit.entries()] == ["kill_switch.resume"]


def test_halt_lands_even_without_or_with_a_broken_audit(clock: FakeClock, tmp_path: Path) -> None:
    docs = FakeDocStore()
    _, put = lines()
    assert run(_store(docs), None, "halt", "global", reason="r", yes=False, out=put) == 1
    assert docs.snapshot("kill_switches/global")[1]["halted"] is True  # type: ignore[index]

    objs = FakeObjectStore()
    objs.fail = ConnectionError("down")
    broken = FallbackAuditLog(GcsAuditLog(objs, clock), tmp_path / "f.jsonl")
    assert run(_store(docs), broken, "halt", "trading", reason="r", yes=False, out=put) == 1
    assert docs.snapshot("kill_switches/trading")[1]["halted"] is True  # type: ignore[index]
    assert json.loads((tmp_path / "f.jsonl").read_text())["action"] == "kill_switch.halt"


def test_checkpoint_refuses_to_write_over_a_broken_chain(clock: FakeClock) -> None:
    objs = FakeObjectStore()
    log = GcsAuditLog(objs, clock)
    for i in range(3):
        log.append(actor="a", action="x", inputs={"i": i}, outcome="ok")
    heads = HeadCheckpointStore(FakeObjectStore(), "entries/")
    _, put = lines()
    assert checkpoint(log, heads, write=True, now=NOW, out=put) == 0
    cp = heads.read()
    assert cp is not None
    assert cp.seq == 3
    objs.objects["entries/000000000002.json"] = objs.objects["entries/000000000001.json"]
    assert checkpoint(log, heads, write=True, now=NOW, out=put) == 1
    assert heads.read() == cp  # unchanged


@pytest.mark.parametrize("cmd", ["halt", "resume"])
def test_scope_and_reason_required(cmd: str) -> None:
    _, put = lines()
    assert run(_store(FakeDocStore()), None, cmd, None, reason="r", yes=True, out=put) == 2
    assert run(_store(FakeDocStore()), None, cmd, "x", reason=" ", yes=True, out=put) == 2
