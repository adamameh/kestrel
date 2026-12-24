"""Prove the Phase 4E IAM wall as each service account. YOU run this, from your
own ADC, while var.wall_test = true is applied (TokenCreator on the research SAs
and the orchestrator; set it back to false and apply again afterwards):

    export KESTREL_MODE=paper
    uv run python scripts/prove_governance_wall.py
    uv run python scripts/prove_governance_wall.py --expect-lake-read   # after the lake flip
    uv run python scripts/prove_governance_wall.py --with-promotion     # kst-promotion JIT grant on

How (review): every identity's token is minted AND checked with tokeninfo to act
as that service account before any check runs. Bucket, topic and subscription
checks use testIamPermissions: it reflects IAM only, has no side effects, and is
not confused by other 403s (requester pays, VPC-SC, retention). Real requests are
used only where IAM Conditions decide (audit-log prefixes; Firestore databases),
since testIamPermissions on a bucket does not evaluate object-name conditions.

Research (team-research, svc-research) MUST NOT: list/get/create in the holdout;
list/get/create in the ledger; create/delete in the head bucket; create in the
audit log; consume the submissions or dead-letter subscriptions. MUST: publish
to the submissions topic; list the research lake only with --expect-lake-read.
Governance MUST: list/get/create in the ledger, consume the submissions
subscription; MUST NOT: delete in the ledger, create/delete in the head bucket
(F03), list the holdout, create in the audit log outside governance/. Orchestrator MUST NOT
create in the audit log under governance/ or in kestrel-control; MUST create and
delete a doc in kestrel-runtime. Promotion (--with-promotion) MUST list/get the
holdout and MUST NOT create in it or list the ledger. The ledger, holdout and
audit-head bucket policies MUST hold no projectViewer/projectEditor member (read
with your own ADC; "allowed" = clean).

Writes: only the runtime Firestore doc (deleted at once). A real create that
succeeds where it must be denied leaves a wall-test/ object and prints WALL
BREACH. Nothing is published. Exit 0 only if every check matches.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from google.api_core import exceptions as gexc

from kestrel_core.config import load_settings

Expect = Literal["denied", "allowed"]
Got = Literal["denied", "allowed", "error"]


@dataclass(frozen=True)
class Check:
    who: str
    what: str
    expect: Expect
    run: Callable[[], object]


@dataclass(frozen=True)
class Result:
    check: Check
    got: Got
    detail: str

    @property
    def ok(self) -> bool:
        return self.got == self.check.expect


def classify(fn: Callable[[], object]) -> tuple[Got, str]:
    """A probe returning False = denied (testIamPermissions without the
    permission); True or None = allowed. For real requests a 403/PermissionDenied
    = denied. Anything else = error: an error never counts as denied (a typo or a
    missing bucket must not pass as a wall)."""
    try:
        got = fn()
    except (gexc.Forbidden, gexc.PermissionDenied) as exc:
        return "denied", type(exc).__name__
    except Exception as exc:  # noqa: BLE001 - reported, counts as a failed check
        return "error", f"{type(exc).__name__}: {exc}"[:200]
    return ("denied", "not held") if got is False else ("allowed", "")


CONVENIENCE: tuple[str, ...] = ("projectViewer:", "projectEditor:")


def convenience_members(bindings: Any) -> list[str]:
    """projectViewer/projectEditor members in a bucket policy's bindings (owner,
    4E: none may exist on the sealed buckets; projectOwner stays)."""
    return sorted({m for b in bindings for m in b.get("members", ())
                   if str(m).startswith(CONVENIENCE)})  # fmt: skip


def holds(test: Callable[[list[str]], Any], permission: str) -> Callable[[], bool]:
    """testIamPermissions probe: the caller holds ``permission`` on the resource."""
    return lambda: permission in set(test([permission]))


def run_checks(checks: Sequence[Check]) -> list[Result]:
    return [Result(c, *classify(c.run)) for c in checks]


def _checks(  # noqa: PLR0915 - one flat list of checks reads best
    expect_lake_read: bool, with_promotion: bool
) -> list[Check]:  # pragma: no cover
    from google.cloud import firestore  # noqa: PLC0415

    from kestrel_gcp.identity import (  # noqa: PLC0415
        assert_identity,
        credentials_for,
        publisher_client,
        storage_client,
        subscriber_client,
    )
    from kestrel_validation.stores import load_store_config  # noqa: PLC0415

    cfg = load_store_config()
    if cfg.backend != "gcs" or cfg.project is None:
        raise SystemExit("config/governance/stores.json must be the gcs backend")
    project = cfg.project
    lake = f"{project}-kestrel-research-lake"
    hb, lb, headb, ab = (cfg.bucket(b) for b in ("holdout", "ledger", "head", "audit"))

    def sa(short: str) -> str:
        return f"kst-{short}@{project}.iam.gserviceaccount.com"

    # Preflight: a failed impersonation is also a 403 and would read as "denied".
    # Every token is minted and checked to act as its account, or nothing runs.
    who_all = ["team-research", "svc-research", "governance", "orchestrator"]
    who_all += ["promotion"] if with_promotion else []
    creds = {}
    for short in who_all:
        cr = credentials_for(sa(short))
        try:
            assert_identity(cr, sa(short))
        except Exception as exc:
            raise SystemExit(
                f"cannot act as kst-{short} ({type(exc).__name__}: {exc}); apply "
                "wall_test = true and the governance (+ promotion) JIT grants first"
            ) from exc
        creds[short] = cr

    def bucket_test(short: str, bucket: str) -> Callable[[list[str]], Any]:
        b = storage_client(project, sa(short)).bucket(bucket)

        def test(perms: list[str]) -> Any:
            return b.test_iam_permissions(perms)

        return test

    def topic_test(short: str, topic: str) -> Callable[[list[str]], Any]:
        pub = publisher_client(sa(short))
        path = pub.topic_path(project, topic)
        return lambda perms: (
            pub.test_iam_permissions(request={"resource": path, "permissions": perms}).permissions
        )

    def sub_test(short: str, subscription: str) -> Callable[[list[str]], Any]:
        sub = subscriber_client(sa(short))
        path = sub.subscription_path(project, subscription)
        return lambda perms: (
            sub.test_iam_permissions(request={"resource": path, "permissions": perms}).permissions
        )

    def creates(short: str, bucket: str, name: str) -> Callable[[], object]:
        blob = storage_client(project, sa(short)).bucket(bucket).blob(name)
        return lambda: blob.upload_from_string(b"wall-test", if_generation_match=0)

    def iam(
        short: str, test: Callable[[list[str]], Any], what: str, perm: str, expect: Expect
    ) -> Check:
        return Check(short, f"{what}: {perm}", expect, holds(test, perm))

    probe = f"wall-test-{uuid.uuid4().hex}"
    topic = cfg.submissions_topic or ""
    subn = cfg.submissions_subscription or ""
    dead = "kestrel-trial-submissions-dead-hold"
    out: list[Check] = []
    for who in ("team-research", "svc-research"):
        out += [
            iam(who, bucket_test(who, hb), "holdout", p, "denied")
            for p in ("storage.objects.list", "storage.objects.get", "storage.objects.create")
        ]
        out += [
            iam(who, bucket_test(who, lb), "ledger", p, "denied")
            for p in ("storage.objects.list", "storage.objects.get", "storage.objects.create")
        ]
        out += [
            iam(who, bucket_test(who, headb), "head", p, "denied")
            for p in ("storage.objects.create", "storage.objects.delete")
        ]
        out += [
            iam(who, bucket_test(who, ab), "audit log", "storage.objects.create", "denied"),
            iam(
                who,
                bucket_test(who, lake),
                "research lake",
                "storage.objects.list",
                "allowed" if expect_lake_read else "denied",
            ),
            iam(
                who, topic_test(who, topic), "submissions topic", "pubsub.topics.publish", "allowed"
            ),
            iam(
                who,
                sub_test(who, subn),
                "submissions sub",
                "pubsub.subscriptions.consume",
                "denied",
            ),
            iam(
                who,
                sub_test(who, dead),
                "dead-letter sub",
                "pubsub.subscriptions.consume",
                "denied",
            ),
        ]
    g = "governance"
    out += [
        iam(g, bucket_test(g, lb), "ledger", p, "allowed")
        for p in ("storage.objects.list", "storage.objects.get", "storage.objects.create")
    ]
    out += [
        iam(g, bucket_test(g, lb), "ledger", "storage.objects.delete", "denied"),
        iam(g, bucket_test(g, headb), "head", "storage.objects.create", "denied"),
        iam(g, bucket_test(g, headb), "head", "storage.objects.delete", "denied"),
        iam(g, bucket_test(g, hb), "holdout", "storage.objects.list", "denied"),
        iam(g, sub_test(g, subn), "submissions sub", "pubsub.subscriptions.consume", "allowed"),
        Check(
            g,
            "create in audit log under entries/ (prefix condition)",
            "denied",
            creates(g, ab, f"entries/{probe}"),
        ),
        Check(
            "orchestrator",
            "create in audit log under governance/ (prefix condition)",
            "denied",
            creates("orchestrator", ab, f"governance/{probe}"),
        ),
    ]
    # Sealed buckets carry no projectViewer/projectEditor binding (read with your
    # own ADC: reading a bucket policy needs owner rights). False = FAIL.
    from google.cloud import storage  # type: ignore[attr-defined]  # noqa: PLC0415

    owner = storage.Client(project=project)

    def clean(bucket: str) -> Callable[[], bool]:
        def probe() -> bool:
            pol = owner.bucket(bucket).get_iam_policy(requested_policy_version=3)
            return not convenience_members(pol.bindings)

        return probe

    out += [Check("owner", f"no projectViewer/projectEditor binding on {b}", "allowed", clean(b))
            for b in (lb, hb, headb)]  # fmt: skip
    if with_promotion:
        p_ = "promotion"
        out += [
            iam(p_, bucket_test(p_, hb), "holdout", "storage.objects.list", "allowed"),
            iam(p_, bucket_test(p_, hb), "holdout", "storage.objects.get", "allowed"),
            iam(p_, bucket_test(p_, hb), "holdout", "storage.objects.create", "denied"),
            iam(p_, bucket_test(p_, lb), "ledger", "storage.objects.list", "denied"),
        ]
    orch = creds["orchestrator"]
    doc = f"wall-test-{uuid.uuid4().hex}"

    def control_write() -> None:
        db = firestore.Client(project=project, credentials=orch, database="kestrel-control")
        db.collection("wall_test").document(doc).create({"probe": True})

    def runtime_write_then_delete() -> None:
        db = firestore.Client(project=project, credentials=orch, database="kestrel-runtime")
        ref = db.collection("wall_test").document(doc)
        ref.create({"probe": True})
        ref.delete()

    out += [
        Check("orchestrator", "create doc in kestrel-control", "denied", control_write),
        Check("orchestrator", "create+delete doc in kestrel-runtime", "allowed",
              runtime_write_then_delete),
    ]  # fmt: skip
    return out


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Prove the governance IAM wall (real requests).")
    ap.add_argument("--expect-lake-read", action="store_true")
    ap.add_argument(
        "--with-promotion",
        action="store_true",
        help="kst-promotion JIT grant is on: also check the holdout reader",
    )
    args = ap.parse_args(argv)
    load_settings()  # paper-mode assertion first
    results = run_checks(_checks(args.expect_lake_read, args.with_promotion))
    for r in results:
        mark = "PASS" if r.ok else "FAIL"
        sys.stdout.write(f"{mark}  {r.check.who:<14} {r.check.what:<58} expect={r.check.expect} "
                         f"got={r.got} {r.detail}\n")  # fmt: skip
    bad = [r for r in results if not r.ok]
    sys.stdout.write(f"\n{len(results) - len(bad)}/{len(results)} checks as expected\n")
    if any(r.got == "allowed" and r.check.expect == "denied" for r in bad):
        sys.stdout.write("WALL BREACH: a denied action succeeded. Halt research; tell the owner.\n")
    return 0 if not bad else 1


if __name__ == "__main__":
    raise SystemExit(main())
