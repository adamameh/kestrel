"""Phase 4E: governance ledgers on a create-only object store (cloud-free tests
with an in-memory object store standing in for the governance bucket)."""

from __future__ import annotations

import ast
import json
import threading
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from tests.validation.fake_cloud import GCS, FakeCloud, use_fake_cloud
from tests.validation.helpers import register

from kestrel_validation import gates, stores
from kestrel_validation.chain_store import CheckpointAnchor, MemoryObjects, ObjectChainStore
from kestrel_validation.gates import GateIntegrityError, RevocationBody
from kestrel_validation.stores import StoreConfigError, load_store_config
from kestrel_validation.trials import (
    GENESIS_HASH,
    LedgerEntry,
    LedgerIntegrityError,
    RegistryRefusedError,
    governance_registry,
)

REPO = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 12, 21, 12, tzinfo=UTC)


@pytest.fixture
def cloud(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeCloud]:
    yield from use_fake_cloud(tmp_path, monkeypatch, FakeCloud())


# ------------------------------------------------------------------ chain store


def _entry(cur: Sequence[LedgerEntry], actor: str = "governance") -> LedgerEntry:
    tmp = LedgerEntry(seq=len(cur) + 1, timestamp=T0, actor=actor, kind="family",
                      body={"family_id": f"fam-{len(cur)}", "hypothesis": {}},
                      prev_hash=cur[-1].hash if cur else GENESIS_HASH,
                      hash=GENESIS_HASH)  # fmt: skip
    return tmp.model_copy(update={"hash": tmp.compute_hash()})


def _store(objs: MemoryObjects) -> ObjectChainStore[LedgerEntry]:
    # Schema checks of the body are the registry's; here only the chain.
    def verify(es: Sequence[LedgerEntry]) -> None:
        prev = GENESIS_HASH
        for i, e in enumerate(es, 1):
            if e.seq != i or e.prev_hash != prev or e.compute_hash() != e.hash:
                raise LedgerIntegrityError(f"bad at {i}")
            prev = e.hash

    return ObjectChainStore(objs, prefix="trials/", model=LedgerEntry, verify=verify,
                            integrity_error=LedgerIntegrityError)  # fmt: skip


def test_entries_are_create_only_objects_one_per_seq() -> None:
    objs = MemoryObjects()
    s = _store(objs)
    for _ in range(3):
        s.append(_entry, lambda _e: None)
    assert sorted(objs.data) == [f"trials/{i:012d}.json" for i in (1, 2, 3)]
    assert [e.seq for e in _store(objs).entries()] == [1, 2, 3]


def test_concurrent_appenders_stay_linear_and_rerun_checks() -> None:
    objs = MemoryObjects()
    a, b = _store(objs), _store(objs)
    seen: list[int] = []
    a.append(_entry, lambda _e: None)

    def build_b(cur: Sequence[LedgerEntry]) -> LedgerEntry:
        seen.append(len(cur))
        if len(seen) == 1:  # a wins the race for seq 2 while b is building
            a.append(_entry, lambda _e: None)
        return _entry(cur, actor="other")

    e = b.append(build_b, lambda _e: None)
    assert seen == [1, 2]  # b re-read the new head and re-ran its build (checks)
    assert e.seq == 3
    assert [x.seq for x in _store(objs).entries()] == [1, 2, 3]


def test_threads_never_fork_the_chain() -> None:
    objs = MemoryObjects()
    stores_ = [_store(objs) for _ in range(4)]
    ts = [threading.Thread(target=lambda s=s: [s.append(_entry, lambda _e: None)
                                               for _ in range(5)]) for s in stores_]  # fmt: skip
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert [e.seq for e in _store(objs).entries()] == list(range(1, 21))


class LandsThenTimesOut(MemoryObjects):
    """create() stores the object but reports failure (a timeout after landing)."""

    def create(self, name: str, data: bytes) -> bool:
        super().create(name, data)
        return False


def test_append_that_landed_before_a_timeout_counts_once() -> None:
    objs = LandsThenTimesOut()
    commits: list[int] = []
    e = _store(objs).append(_entry, lambda x: commits.append(x.seq))
    assert e.seq == 1
    assert commits == [1]
    assert len(objs.data) == 1


def test_rewritten_or_removed_objects_fail_closed() -> None:
    objs = MemoryObjects()
    s = _store(objs)
    s.append(_entry, lambda _e: None)
    s.append(_entry, lambda _e: None)
    good = objs.data["trials/000000000001.json"]
    objs.data["trials/000000000001.json"] = good.replace(b"fam-0", b"fam-X")
    with pytest.raises(LedgerIntegrityError):
        _store(objs).entries()  # a fresh reader re-verifies every object
    objs.data["trials/000000000001.json"] = good
    del objs.data["trials/000000000002.json"]
    with pytest.raises(LedgerIntegrityError, match="changed or disappeared"):
        s.entries()  # the cached reader notices its last object is gone


# ------------------------------------------------------------------ config


def test_committed_config_is_gcs_with_impersonation_and_separate_identities() -> None:
    cfg = load_store_config(REPO / "config" / "governance" / "stores.json")
    assert cfg.backend == "gcs"
    assert cfg.impersonate
    assert cfg.governance_sa
    assert cfg.governance_sa.startswith("kst-governance@")
    assert cfg.promotion_sa
    assert cfg.promotion_sa.startswith("kst-promotion@")
    p = cfg.project
    assert cfg.ledger_bucket == f"{p}-kestrel-governance-ledger"  # infra/governance.tf
    assert cfg.holdout_bucket == f"{p}-kestrel-holdout"
    assert cfg.audit_bucket == f"{p}-kestrel-audit-log"
    assert cfg.head_bucket == f"{p}-kestrel-audit-head"


@pytest.mark.parametrize("bad", [
    {"backend": "gcs"},
    {**GCS, "holdout_bucket": GCS["ledger_bucket"]},
    {**GCS, "promotion_sa": GCS["governance_sa"]},
    {**GCS, "extra": 1},
    {k: v for k, v in GCS.items() if k != "approved_by"},
])  # fmt: skip
def test_bad_config_is_refused(tmp_path: Path, bad: dict[str, object]) -> None:
    p = tmp_path / "s.json"
    p.write_text(json.dumps(bad))
    with pytest.raises(StoreConfigError):
        load_store_config(p)


def test_missing_config_refuses_every_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stores, "STORES_PATH", tmp_path / "absent.json")
    with pytest.raises(StoreConfigError):
        governance_registry()
    with pytest.raises(StoreConfigError):
        gates._governance_gate_store()


def test_gcs_backend_without_installed_cloud_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p = tmp_path / "s.json"
    p.write_text(json.dumps(GCS))
    monkeypatch.setattr(stores, "STORES_PATH", p)
    stores.install_cloud(None)
    with pytest.raises(StoreConfigError, match="no governance cloud installed"):
        governance_registry()


# ------------------------------------------------------------------ registry on gcs


def test_registry_writes_the_governance_bucket_as_governance(cloud: FakeCloud) -> None:
    reg = governance_registry()
    register(reg, "fam-a")
    register(reg, "fam-b")
    ledger = cloud.buckets["ledger-b"]
    assert sorted(ledger.data) == [
        *(f"heads/trials/{n:012d}.json" for n in (1, 2)), *(f"trials/{n:012d}.json" for n in (1, 2))
    ]  # fmt: skip
    assert "head-b" not in cloud.buckets  # nothing is overwritten in audit-head any more (F03)
    cp = json.loads(ledger.data["heads/trials/000000000002.json"])
    assert cp["seq"] == 2
    assert cp["hash"] == reg.head_hash()
    # every append is mirrored to the audit log with its seq and hash
    rec = [e for e in cloud.audit.entries() if e.outcome == "recorded"]
    assert [e.inputs["seq"] for e in rec] == [1, 2]
    assert {role for _, role in cloud.opened} == {"governance"}
    assert "holdout-b" not in {b for b, _ in cloud.opened}
    reg.verify()
    with pytest.raises(RegistryRefusedError):
        register(reg, "fam-a")  # checks still run on the gcs store


def test_registry_checkpoint_missing_or_behind_fails_closed(cloud: FakeCloud) -> None:
    reg = governance_registry()
    register(reg, "fam-a")
    data = cloud.buckets["ledger-b"].data
    register(reg, "fam-b")
    del data["heads/trials/000000000002.json"]  # the newest checkpoint is missing
    with pytest.raises(LedgerIntegrityError):
        reg.verify()
    with pytest.raises(LedgerIntegrityError):
        register(reg, "fam-c")
    del data["heads/trials/000000000001.json"]  # and now every one
    with pytest.raises(ValueError, match="disappeared"):
        reg.verify()  # this process had seen it
    reg = governance_registry()
    with pytest.raises(LedgerIntegrityError, match="no head checkpoint"):
        reg.verify()
    with pytest.raises(LedgerIntegrityError, match="no head checkpoint"):
        register(reg, "fam-c")


def test_gate_store_on_gcs_is_anchored_too(cloud: FakeCloud) -> None:
    store = gates._governance_gate_store()
    store.append(actor="governance", kind="revocation",
                 body=RevocationBody(strategy_id="s1", reason="test"))  # fmt: skip
    assert "gates/000000000001.json" in cloud.buckets["ledger-b"].data
    del cloud.buckets["ledger-b"].data["heads/gates/000000000001.json"]
    with pytest.raises(GateIntegrityError):
        store.entries()


def test_checkpoint_anchor_round_trip() -> None:
    objs = MemoryObjects()
    a = CheckpointAnchor(objs, "ledgers/x.json")
    assert a.read() is None
    a.write(3, "ab" * 32, T0)
    assert a.read() == "ab" * 32


def test_only_the_governance_job_installs_the_real_cloud() -> None:
    """The real GCP wiring is installed only by governance entry points; packages
    never install it (a research process that installed one would still hold no
    IAM grant on the governance buckets)."""
    hits = sorted(
        str(p.relative_to(REPO))
        for root in ("packages", "services", "scripts")
        for p in (REPO / root).rglob("*.py")
        if "install_cloud(" in p.read_text() or "GcpGovernanceCloud(" in p.read_text()
    )
    assert hits == [
        "packages/kestrel_validation/src/kestrel_validation/stores.py",
        "scripts/governance_job.py",
    ]


def test_the_forecast_scripts_cannot_open_the_governance_stores() -> None:
    """governance_job.py stays the single entry point (owner, 2026-12-23): it checks the
    identity, opens the stores and hands them over. The other scripts have no way to."""
    for name in ("copy_heads", "forecast_access", "forecast_cloud", "forecast_govern",
                 "forecast_render"):  # fmt: skip
        tree = ast.parse((REPO / f"scripts/{name}.py").read_text())
        used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        used |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        used |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import | ast.ImportFrom)
                 for a in n.names}  # fmt: skip
        assert not {"GcpGovernanceCloud", "install_cloud", "gcs_objects", "stores",
                    "download_tree", "governance_job"} & used, name  # fmt: skip
    src = (REPO / "scripts/forecast_govern.py").read_text()
    assert "__main__" not in src  # not runnable on its own
    cloud = (REPO / "scripts/forecast_cloud.py").read_text()
    for ledger in ("ForecastLedger", "forecast_store", "AppendOnlyAnchor", "forecast_govern"):
        assert ledger not in cloud, ledger


def test_holdout_reads_on_gcs_use_only_the_promotion_identity() -> None:
    src = (REPO / "packages/kestrel_validation/src/kestrel_validation/promotion.py").read_text()
    assert 'cloud().download_tree(cfg, cfg.bucket("holdout"), "promotion", hold)' in src
    for p in (REPO / "packages").rglob("*.py"):
        text = p.read_text()
        if p.name in ("stores.py", "governance.py"):
            continue
        assert '"promotion")' not in text or p.name == "promotion.py", p
