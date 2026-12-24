"""Phase 4E operator scripts: upload verification compares bucket objects with
the local split manifest (fake listings, no network)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from google.api_core import exceptions as gexc
from scripts.prove_governance_wall import Check, classify, run_checks
from scripts.verify_upload import _md5_b64, check
from tests.validation.gate_world import HOLDOUT_START, write_lake

from kestrel_lake.split import SPLIT_MANIFEST, split_lake


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    write_lake(src, seed=7, drift=lambda _d: 0.0, holdout_drift=0.0)
    split_lake(src, tmp_path / "r", tmp_path / "h", HOLDOUT_START)
    return tmp_path / "h"


def _listing(tree: Path, prefix: str = "") -> dict[str, tuple[int, str | None]]:
    return {f"{prefix}{p.relative_to(tree)}": (p.stat().st_size, _md5_b64(p))
            for p in tree.rglob("*") if p.is_file()}  # fmt: skip


def test_exact_upload_verifies(tree: Path) -> None:
    assert check(tree, _listing(tree, "lake/"), "lake/") == []


def test_missing_changed_and_extra_objects_are_reported(tree: Path) -> None:
    objs = _listing(tree)
    name = next(n for n in objs if n.endswith("holdout.parquet"))
    size, _ = objs[name]
    objs[name] = (size, "AAAA")
    del objs[SPLIT_MANIFEST]
    objs["bars_1m/symbol=QQQ/year=2026/data.parquet"] = (1, "x")
    problems = check(tree, objs, "")
    assert f"checksum/size mismatch {name}" in problems
    assert f"missing object {SPLIT_MANIFEST}" in problems
    assert "unexpected object bars_1m/symbol=QQQ/year=2026/data.parquet" in problems


# ------------------------------------------------------------------ prove_governance_wall


def _raise(exc: Exception) -> Callable[[], object]:
    def f() -> object:
        raise exc

    return f


def _err(kind: str) -> Exception:
    """google.api_core exceptions are untyped; build them in one place."""
    cls: Any = getattr(gexc, kind)
    return cls("probe")  # type: ignore[no-any-return]


def test_wall_classification_never_counts_an_error_as_denied() -> None:
    assert classify(_raise(_err("Forbidden")))[0] == "denied"
    assert classify(_raise(_err("PermissionDenied")))[0] == "denied"
    assert classify(_raise(_err("NotFound")))[0] == "error"  # typo'd bucket: not a wall
    assert classify(_raise(RuntimeError("x")))[0] == "error"
    assert classify(lambda: None)[0] == "allowed"


def test_wall_results_pass_only_on_the_expected_outcome() -> None:
    res = run_checks([
        Check("team-research", "read holdout", "denied", _raise(_err("Forbidden"))),
        Check("team-research", "write ledger", "denied", lambda: None),  # a breach
        Check("promotion", "list holdout", "allowed", lambda: None),
        Check("governance", "list ledger", "allowed", _raise(_err("NotFound"))),
    ])  # fmt: skip
    assert [r.ok for r in res] == [True, False, True, False]


def test_drain_refuses_to_start_without_a_trial_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import json  # noqa: PLC0415

    from scripts import governance_job  # noqa: PLC0415
    from tests.validation.fake_cloud import GCS  # noqa: PLC0415

    from kestrel_validation import stores, trials  # noqa: PLC0415

    cfg = tmp_path / "stores.json"
    cfg.write_text(json.dumps(GCS))
    monkeypatch.setattr(stores, "STORES_PATH", cfg)
    monkeypatch.setattr(trials, "CAP_PATH", tmp_path / "absent.json")
    monkeypatch.setenv("KESTREL_MODE", "paper")
    monkeypatch.setattr(governance_job, "_as_governance", lambda _cfg: None)
    assert governance_job.main(["drain"]) == 2
    assert "REFUSED to drain" in capsys.readouterr().out


@pytest.mark.parametrize(
    "cmd", [["drain"], ["evaluate", "--seq", "3", "--hash", "ab"], ["copy-heads"]]
)
def test_governance_job_refuses_any_other_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    cmd: list[str],
) -> None:
    import json  # noqa: PLC0415

    from scripts import governance_job  # noqa: PLC0415
    from tests.validation.fake_cloud import GCS  # noqa: PLC0415

    from kestrel_gcp import identity  # noqa: PLC0415
    from kestrel_validation import stores  # noqa: PLC0415

    cfg = tmp_path / "stores.json"
    cfg.write_text(json.dumps(GCS))
    monkeypatch.setattr(stores, "STORES_PATH", cfg)
    monkeypatch.setenv("KESTREL_MODE", "paper")
    monkeypatch.setattr(governance_job, "credentials_for", lambda _who: FakeCreds())
    research = "kst-team-research@p.iam.gserviceaccount.com"
    monkeypatch.setattr(identity, "Request", lambda: tokeninfo(research))
    installed: list[object] = []
    monkeypatch.setattr(stores, "install_cloud", installed.append)
    assert governance_job.main(cmd) == 2
    out = capsys.readouterr().out
    assert "REFUSED: not running as the governance service account" in out
    assert "kst-team-research" in out
    assert installed == []  # nothing touched the governance stores


# ------------------------------------------------------------------ identity


class FakeCreds:
    def __init__(self) -> None:
        self.valid = False
        self.token: str | None = None

    def refresh(self, _req: object) -> None:
        self.valid, self.token = True, "SECRET-TOKEN-X"


def tokeninfo(email: str | None, status: int = 200) -> Any:
    from types import SimpleNamespace  # noqa: PLC0415

    seen: list[dict[str, Any]] = []

    def req(**kw: Any) -> Any:
        seen.append(kw)
        if "url" not in kw:  # a refresh call
            return SimpleNamespace(status=200, data=b"{}")
        payload = {} if email is None else {"email": email}
        return SimpleNamespace(status=status, data=json.dumps(payload).encode())

    req.seen = seen  # type: ignore[attr-defined]
    return req


def test_identity_is_checked_against_tokeninfo_with_the_token_in_the_body() -> None:
    from kestrel_gcp.identity import TOKENINFO, IdentityError, assert_identity  # noqa: PLC0415

    want = "kst-governance@p.iam.gserviceaccount.com"
    req = tokeninfo(want)
    assert_identity(FakeCreds(), want, req)
    call = req.seen[-1]  # after the refresh call
    assert call["url"] == TOKENINFO
    assert "SECRET-TOKEN-X" not in call["url"]  # never in a URL (logs)
    assert call["body"] == b"access_token=SECRET-TOKEN-X"
    for bad in (tokeninfo("owner@example.com"), tokeninfo(None), tokeninfo(want, status=400)):
        with pytest.raises(IdentityError):
            assert_identity(FakeCreds(), want, bad)


@pytest.mark.parametrize("impersonate", [True, False])
def test_governance_cloud_refuses_a_client_that_is_not_the_role_identity(
    monkeypatch: pytest.MonkeyPatch, impersonate: bool
) -> None:
    """Review #9: with impersonate=false the ambient identity is checked too."""
    from tests.validation.fake_cloud import GCS  # noqa: PLC0415

    from kestrel_gcp import governance, identity  # noqa: PLC0415
    from kestrel_gcp.identity import IdentityError  # noqa: PLC0415
    from kestrel_validation.stores import StoreConfig  # noqa: PLC0415

    cfg = StoreConfig.model_validate({**GCS, "impersonate": impersonate})
    asked: list[str | None] = []

    def creds(who: str | None) -> FakeCreds:
        asked.append(who)
        return FakeCreds()

    monkeypatch.setattr(governance, "credentials_for", creds)
    monkeypatch.setattr(identity, "Request", lambda: tokeninfo(cfg.identity("governance")))
    with pytest.raises(IdentityError):
        governance.GcpGovernanceCloud().objects(cfg, cfg.bucket("holdout"), "promotion")
    assert asked == [cfg.identity("promotion") if impersonate else None]


def test_iam_probe_reads_only_the_held_permissions() -> None:
    from scripts.prove_governance_wall import holds  # noqa: PLC0415

    held = {"pubsub.topics.publish"}

    def test(perms: list[str]) -> list[str]:
        return [p for p in perms if p in held]

    assert classify(holds(test, "pubsub.topics.publish")) == ("allowed", "")
    assert classify(holds(test, "storage.objects.get"))[0] == "denied"

    def missing(_perms: list[str]) -> list[str]:
        raise _err("NotFound")

    assert classify(holds(missing, "storage.objects.get"))[0] == "error"  # never "denied"


def test_convenience_bindings_are_detected_and_project_owner_is_not() -> None:
    from scripts.prove_governance_wall import convenience_members  # noqa: PLC0415

    sealed = [
        {"role": "roles/storage.legacyBucketOwner", "members": {"projectOwner:p"}},
        {"role": "roles/storage.objectViewer", "members": {"serviceAccount:kst-promotion@p"}},
    ]
    assert convenience_members(sealed) == []
    default = [
        *sealed,
        {"role": "roles/storage.legacyBucketReader", "members": {"projectViewer:p"}},
        {"role": "roles/storage.legacyObjectOwner", "members": {"projectEditor:p"}},
    ]
    assert convenience_members(default) == ["projectEditor:p", "projectViewer:p"]
