"""F03: the one-time copy of the overwritten head checkpoints to create-only objects."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from scripts import governance_job
from scripts.copy_heads import OLD_AUDIT, OLD_GATES, OLD_TRIALS, Ledger, copy_heads
from tests.validation.fake_cloud import GCS, FakeCloud
from tests.validation.helpers import register

from kestrel_core.audit import InMemoryAuditLog
from kestrel_core.clock import FakeClock
from kestrel_gcp.audit_gcs import GcsAuditLog, HeadCheckpointStore
from kestrel_validation import stores
from kestrel_validation.chain_store import AppendOnlyAnchor, MemoryObjects
from kestrel_validation.trials import LedgerIntegrityError, governance_registry

T0 = datetime(2026, 12, 24, 12, tzinfo=UTC)
TRIALS = ["a" * 64, "b" * 64, "c" * 64]


def _head(seq: int, h: str) -> bytes:
    return json.dumps({"seq": seq, "hash": h, "written_at": T0.isoformat()}).encode()


class World:
    def __init__(self) -> None:
        self.old, self.new, self.log = MemoryObjects(), MemoryObjects(), MemoryObjects()
        self.audit = InMemoryAuditLog(FakeClock(T0))
        self.trials = list(TRIALS)
        self.chains = {p: GcsAuditLog(self.log, FakeClock(T0), prefix=p)
                       for p in ("entries/", "governance/")}  # fmt: skip
        for p, n in (("entries/", 2), ("governance/", 4)):
            for i in range(n):
                self.chains[p].append(actor=p, action="x", inputs={"i": i}, outcome="ok")
        self.old.data[OLD_TRIALS] = _head(3, TRIALS[2])
        self.old.data[OLD_AUDIT] = _head(3, self.chains["governance/"].entries()[2].hash)
        self.lines: list[str] = []

    def run(self, *, apply: bool = True) -> int:
        self.lines.clear()
        return copy_heads(
            ledgers={"trials": Ledger(self.trials, OLD_TRIALS, "heads/trials/"),
                     "gates": Ledger([], OLD_GATES, "heads/gates/")},
            chains=self.chains, old=self.old, new=self.new, audit=self.audit,
            now=lambda: T0, apply=apply, out=self.lines.append,
        )  # fmt: skip


def test_the_copy_makes_one_checkpoint_per_entry_and_finds_the_audit_chain() -> None:
    w = World()
    before = dict(w.old.data)
    assert w.run(apply=False) == 0
    assert "dry run" in w.lines[-1]
    assert (w.new.data, len(w.audit.entries())) == ({}, 0)

    assert w.run() == 0
    assert w.lines[-1] == "copied and verified"
    anchor = AppendOnlyAnchor(w.new, "heads/trials/")
    assert anchor.position() == (3, TRIALS[2])
    anchor.write(4, "d" * 64, T0)  # the ledger can go on
    cp = HeadCheckpointStore(w.new, "governance/").read()
    assert cp is not None
    assert cp.seq == 3
    assert HeadCheckpointStore(w.new, "entries/").read() is None
    assert w.old.data == before
    (note,) = w.audit.entries()
    assert (note.action, note.inputs) == ("heads.copy", {"trials": 3, "gates": 0, "audit": 1})

    w.trials.append("d" * 64)
    copied = dict(w.new.data)
    assert w.run() == 0  # again, after the ledger moved on
    assert w.lines[-1] == "nothing left to copy"
    assert w.new.data == copied


def test_an_interrupted_copy_is_finished_by_running_it_again() -> None:
    whole = World()
    whole.run()
    for k in range(len(whole.new.data)):
        w = World()
        real, left = w.new.create, [k]

        def create(name: str, data: bytes, real=real, left=left) -> bool:  # type: ignore[no-untyped-def]
            if left[0] == 0:
                raise ConnectionError("killed")
            left[0] -= 1
            return bool(real(name, data))

        w.new.create = create  # type: ignore[method-assign]
        with pytest.raises(ConnectionError):
            w.run()
        assert len(w.new.data) == k
        w.new.create = real  # type: ignore[method-assign]
        assert w.run() == 0
        assert w.new.data == whole.new.data


@pytest.mark.parametrize("wrong", [
    "old hash", "old behind", "old ahead", "old missing", "new hash", "new ahead", "audit unknown",
    "audit first", "audit broken",
])  # fmt: skip
def test_any_disagreement_refuses_and_writes_nothing(wrong: str) -> None:
    w = World()
    new = "heads/trials/{:012d}.json"
    if wrong == "old hash":
        w.old.data[OLD_TRIALS] = _head(3, "f" * 64)
    elif wrong == "old behind":
        w.old.data[OLD_TRIALS] = _head(2, TRIALS[1])  # a crash before F03: the owner decides
    elif wrong == "old ahead":
        w.old.data[OLD_TRIALS] = _head(4, "d" * 64)
    elif wrong == "old missing":
        del w.old.data[OLD_TRIALS]
    elif wrong == "new hash":
        w.new.data[new.format(1)] = _head(1, "f" * 64)
    elif wrong == "new ahead":
        for i, h in enumerate([*TRIALS, "d" * 64], 1):
            w.new.data[new.format(i)] = _head(i, h)
    elif wrong == "audit unknown":
        w.old.data[OLD_AUDIT] = _head(3, "f" * 64)
    elif wrong == "audit first":
        HeadCheckpointStore(w.new, "governance/").write(1, "f" * 64, T0)
    else:
        name = f"entries/{1:012d}.json"
        w.log.data[name] = w.log.data[name].replace(b'"ok"', b'"no"')
    before = dict(w.new.data)
    assert w.run() == 1
    assert w.lines == [w.lines[0]]
    assert w.lines[0].startswith("REFUSED, nothing copied: ")
    assert (w.new.data, len(w.audit.entries())) == (before, 0)


def test_the_governance_job_copies_a_real_ledger_and_reopens_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = tmp_path / "stores.json"
    cfg.write_text(json.dumps(GCS))
    cloud = FakeCloud()
    monkeypatch.setattr(stores, "STORES_PATH", cfg)
    monkeypatch.setenv("KESTREL_MODE", "paper")
    monkeypatch.setattr(governance_job, "_as_governance", lambda _cfg: None)
    monkeypatch.setattr(governance_job, "GcpGovernanceCloud", lambda: cloud)
    try:
        stores.install_cloud(cloud)
        reg = governance_registry()
        register(reg, "fam-a")
        register(reg, "fam-b")
        # Put it back to how it was before F03.
        data = cloud.buckets["ledger-b"].data
        old = cloud.objects(stores.load_store_config(), "head-b", "governance")
        old.data[OLD_TRIALS] = data["heads/trials/000000000002.json"]
        for n in (1, 2):
            del data[f"heads/trials/{n:012d}.json"]
        with pytest.raises(LedgerIntegrityError, match="no head checkpoint"):
            governance_registry().verify()  # closed until the copy has run
        assert governance_job.main(["copy-heads"]) == 0
        assert "dry run" in capsys.readouterr().out
        assert governance_job.main(["copy-heads", "--apply"]) == 0
        assert "copied and verified" in capsys.readouterr().out
        reg = governance_registry()
        reg.verify()
        register(reg, "fam-c")
        assert "holdout-b" not in {b for b, _ in cloud.opened}
        assert {role for _, role in cloud.opened} == {"governance"}
    finally:
        stores.install_cloud(None)
