"""The access check: its matrix is the Terraform one, and a wrong grant fails it."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from google.api_core import exceptions as gexc
from scripts import forecast_access as fa
from tests.test_infra_guard import local

JOBS: tuple[fa.Job, ...] = ("ingest", "govern", "forecast", "digest")


def _denied() -> Exception:
    cls: Any = gexc.Forbidden
    return cls("probe")  # type: ignore[no-any-return]


class Fake:
    """IAM exactly as the check expects it, except for what a test changes."""

    def __init__(self, job: fa.Job) -> None:
        self.job = job
        self.held = {(e.kind, e.name, e.permission) for e in fa.expected(job) if e.allowed}
        self.prefixes = {p for p, owner in fa.PREFIXES.items() if owner == job}
        self.objects: dict[str, bytes] = {}
        self.exists_error = False
        self.can_write_control = False

    def tester(self, kind: fa.Kind, name: str) -> Callable[[list[str]], Any]:
        return lambda perms: [p for p in perms if (kind, name, p) in self.held]

    def forward(self) -> Any:
        return self

    def create(self, name: str, data: bytes) -> bool:
        if name.split("/", maxsplit=1)[0] not in self.prefixes or (
            self.exists_error and name in self.objects
        ):
            raise _denied()
        if name in self.objects:
            return False
        self.objects[name] = data
        return True

    def control_read(self) -> bool:
        return True

    def control_write(self) -> None:
        if not self.can_write_control:
            raise _denied()


def _run(cloud: Fake) -> tuple[int, list[str]]:
    lines: list[str] = []
    rc = fa.run(cloud.job, cloud, lambda _e, m: lines.append(m))
    return rc, [x for x in lines if x.startswith("FAIL")]


@pytest.mark.parametrize("job", JOBS)
def test_the_intended_access_passes_and_leaves_one_object_per_own_prefix(job: fa.Job) -> None:
    cloud = Fake(job)
    assert _run(cloud) == (0, [])
    assert set(cloud.objects) == {f"{p}/access-check.json" for p in cloud.prefixes}


@pytest.mark.parametrize("job", JOBS)
def test_every_single_difference_fails(job: fa.Job) -> None:
    for e in fa.expected(job):
        cloud = Fake(job)
        cloud.held ^= {(e.kind, e.name, e.permission)}
        rc, bad = _run(cloud)
        assert (rc, len(bad)) == (1, 1), e
    for p in fa.PREFIXES:
        cloud = Fake(job)
        cloud.prefixes ^= {p}
        assert _run(cloud)[0] == 1, p
    cloud = Fake(job)
    cloud.can_write_control = True
    assert _run(cloud)[0] == 1


def test_a_second_create_that_is_not_seen_as_existing_fails() -> None:
    cloud = Fake("govern")
    cloud.exists_error = True  # what an unhandled 403 would look like
    rc, bad = _run(cloud)
    assert (rc, len(bad)) == (1, 2)


def test_an_error_is_never_a_pass() -> None:
    class Down(Fake):
        def tester(self, kind: fa.Kind, name: str) -> Callable[[list[str]], Any]:  # noqa: ARG002
            def boom(_perms: list[str]) -> Any:
                raise ConnectionError("no route")

            return boom

    cloud = Down("digest")
    rc, bad = _run(cloud)
    assert (rc, len(bad)) == (1, len(fa.expected("digest")))


def test_the_matrix_is_the_terraform_one() -> None:
    sa = {j: local("forecast_jobs")[j]["sa"] for j in JOBS}
    assert {p: sa[j] for p, j in fa.PREFIXES.items()} == local("forward_creators")
    secrets = local("secrets")
    assert set(fa.SECRETS) == set(secrets)
    for name, job in fa.SECRETS.items():
        assert (secrets[name] in sa.values()) == (job is not None)
        assert job is None or secrets[name] == sa[job]
    sealed = local("sealed_bucket_grants")
    for j in JOBS:
        got = {(e.name, e.permission) for e in fa.expected(j) if e.kind == "bucket" and e.allowed}
        for bucket in ("ledger", "holdout", "head"):
            granted = any(sa[j] in who for who in sealed[bucket].values())
            assert any(n == bucket for n, _ in got) == granted, (j, bucket)
    readers = {v["sa"] for v in local("firestore_access").values() if v["db"] == "control"}
    assert set(sa.values()) <= readers


def test_no_check_reads_a_secret_value() -> None:
    from pathlib import Path  # noqa: PLC0415

    assert "access_secret_version" not in Path(fa.__file__).read_text()
