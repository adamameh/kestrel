"""Prove what each forecast job's account can and cannot do (Phase 5A.2b, before go-live).
Not an entry point. Run once per job, as that job (RUNBOOK):

    scripts.forecast_cloud check-access --job ingest|forecast|digest
    scripts.governance_job forecast-check-access

Most checks ask Google's testIamPermissions, which has no side effects; no secret value
is read. Real requests are used where an IAM Condition decides: creating objects in the
forward bucket, and Firestore. Each account leaves one small ``access-check.json`` under
its own prefixes, and creates it twice: the second time must read as "already exists".
An error never counts as denied.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol

from google.auth.transport.requests import AuthorizedSession
from google.cloud import firestore, secretmanager
from scripts.prove_governance_wall import Check, Expect, Result, holds, run_checks

from kestrel_gcp.audit_gcs import GcsObjectStore
from kestrel_gcp.identity import (
    credentials_for,
    publisher_client,
    storage_client,
    subscriber_client,
)

Job = Literal["ingest", "govern", "forecast", "digest"]
Kind = Literal["bucket", "topic", "subscription", "secret", "job"]

PREFIXES: Final[dict[str, Job]] = {
    "snapshots": "ingest", "state": "govern", "scoreboard": "govern", "digest_sent": "digest",
}  # fmt: skip
SECRETS: Final[dict[str, Job | None]] = {
    "alpaca-data-key-id": "ingest", "alpaca-data-secret-key": "ingest",
    "kestrel-slack-alerts-webhook": "digest",
    "alpaca-paper-key-id": None, "alpaca-paper-secret-key": None,  # the executor's, not ours
}  # fmt: skip


@dataclass(frozen=True)
class Expected:
    kind: Kind
    name: str
    permission: str
    allowed: bool


def expected(job: Job) -> list[Expected]:
    """The whole matrix that testIamPermissions can answer."""
    gov = job == "govern"
    out = [Expected("bucket", "forward", f"storage.objects.{p}", allowed=True)
           for p in ("list", "get")]  # fmt: skip
    out += [Expected("bucket", "forward", "storage.objects.delete", allowed=False)]
    out += [Expected("bucket", "ledger", f"storage.objects.{p}", allowed=gov)
            for p in ("list", "get", "create")]  # fmt: skip
    out += [Expected("bucket", "ledger", "storage.objects.delete", allowed=False)]
    out += [Expected("bucket", "holdout", f"storage.objects.{p}", allowed=False)
            for p in ("list", "get", "create")]  # fmt: skip
    out += [
        Expected("bucket", "head", "storage.objects.create", allowed=False),
        Expected("topic", "forecasts", "pubsub.topics.publish", allowed=job == "forecast"),
        Expected("topic", "submissions", "pubsub.topics.publish", allowed=False),
        Expected("subscription", "forecasts", "pubsub.subscriptions.consume", allowed=gov),
    ]
    out += [Expected("secret", s, "secretmanager.versions.access", allowed=owner == job)
            for s, owner in SECRETS.items()]  # fmt: skip
    out += [Expected("job", "kestrel-forecast-govern", f"run.jobs.{p}", allowed=False)
            for p in ("update", "run", "runWithOverrides")]  # fmt: skip
    return out


class Cloud(Protocol):
    def tester(self, kind: Kind, name: str) -> Callable[[list[str]], Any]: ...

    def forward(self) -> Any:
        """create(name, data) -> bool on the forward bucket."""
        ...

    def control_read(self) -> bool: ...

    def control_write(self) -> None: ...


def checks(job: Job, cloud: Cloud) -> list[Check]:
    def say(*, allowed: bool) -> Expect:
        return "allowed" if allowed else "denied"

    out = [Check(job, f"{e.kind} {e.name}: {e.permission}", say(allowed=e.allowed),
                 holds(cloud.tester(e.kind, e.name), e.permission))
           for e in expected(job)]  # fmt: skip

    def twice(name: str) -> Callable[[], bool]:
        def probe() -> bool:
            cloud.forward().create(name, b"{}")
            return cloud.forward().create(name, b"{}") is False

        return probe

    def once(name: str) -> Callable[[], object]:
        return lambda: cloud.forward().create(name, b"{}")

    for prefix, owner in PREFIXES.items():
        if owner == job:
            out.append(Check(job, f"create under {prefix}/, then again = exists", "allowed",
                             twice(f"{prefix}/access-check.json")))  # fmt: skip
        else:
            out.append(Check(job, f"create under {prefix}/", "denied",
                             once(f"{prefix}/access-check-{uuid.uuid4().hex}.json")))  # fmt: skip
    out.append(Check(job, "read the kill switches", "allowed", cloud.control_read))
    out.append(Check(job, "write in kestrel-control", "denied", cloud.control_write))
    return out


class GcpCloud:  # pragma: no cover - real requests, as the job's own account
    def __init__(self, project: str, region: str, names: dict[tuple[Kind, str], str]) -> None:
        self._project, self._region, self._names = project, region, names

    def tester(self, kind: Kind, name: str) -> Callable[[list[str]], Any]:
        real = self._names.get((kind, name), name)
        if kind == "bucket":
            b = storage_client(self._project, None).bucket(real)
            test: Callable[[list[str]], Any] = b.test_iam_permissions
            return test
        if kind == "topic":
            pub = publisher_client(None)
            path = pub.topic_path(self._project, real)
            return lambda perms: pub.test_iam_permissions(
                request={"resource": path, "permissions": perms}).permissions  # fmt: skip
        if kind == "subscription":
            sub = subscriber_client(None)
            path = sub.subscription_path(self._project, real)
            return lambda perms: sub.test_iam_permissions(
                request={"resource": path, "permissions": perms}).permissions  # fmt: skip
        if kind == "secret":
            sm = secretmanager.SecretManagerServiceClient(credentials=credentials_for(None))
            path = f"projects/{self._project}/secrets/{real}"
            return lambda perms: sm.test_iam_permissions(
                request={"resource": path, "permissions": perms}).permissions  # fmt: skip

        def job(perms: list[str]) -> Any:
            r = AuthorizedSession(credentials_for(None)).post(  # type: ignore[no-untyped-call]
                f"https://run.googleapis.com/v2/projects/{self._project}/locations/"
                f"{self._region}/jobs/{real}:testIamPermissions",
                json={"permissions": perms}, timeout=30,
            )  # fmt: skip
            r.raise_for_status()  # any HTTP error is "error", never "denied"
            return r.json().get("permissions", [])

        return job

    def forward(self) -> GcsObjectStore:
        b = storage_client(self._project, None).bucket(self._names["bucket", "forward"])
        return GcsObjectStore(b)

    def _control(self) -> firestore.Client:
        return firestore.Client(project=self._project, credentials=credentials_for(None),
                                database="kestrel-control")  # fmt: skip

    def control_read(self) -> bool:
        doc = self._control().collection("kill_switches").document("forecasting")
        if not doc.get(timeout=10).exists:
            raise RuntimeError("the forecasting switch is not seeded")
        return True

    def control_write(self) -> None:
        name = f"access-check-{uuid.uuid4().hex}"
        self._control().collection("wall_test").document(name).create({"probe": True})


def run(job: Job, cloud: Cloud, say: Callable[[str, str], None]) -> int:
    results: Sequence[Result] = run_checks(checks(job, cloud))
    for r in results:
        say("access", f"{'PASS' if r.ok else 'FAIL'} {job}: {r.check.what}: "
                      f"expect={r.check.expect} got={r.got} {r.detail}")  # fmt: skip
    bad = sum(not r.ok for r in results)
    say("access", f"{job}: {len(results) - bad}/{len(results)} checks as expected")
    return 1 if bad else 0
