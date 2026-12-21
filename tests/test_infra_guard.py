"""Static guard on infra/*.tf, parsed as HCL (python-hcl2), so formatting, key order
or line breaks cannot slip a change past it. No terraform is run here.

It pins:
- the exact set of IAM resources (any new google_*_iam_* resource fails),
- each IAM resource's for_each, role, member and condition expression, exactly,
- the exact grant maps they iterate over (secrets, Firestore, audit buckets) and
  the database names the Firestore grants target,
- no ACL resources, no service account keys, no allUsers/allAuthenticatedUsers,
- nothing scheduled or serving yet, no secret values, no live secret names,
- deletion protection: Firestore delete protection, prevent_destroy on buckets,
  audit retention (90 days, unlocked) and soft delete (30 days).
"""

from __future__ import annotations

import re
from functools import cache
from pathlib import Path
from typing import Any

import hcl2
import pytest

INFRA = Path(__file__).resolve().parents[1] / "infra"

Body = dict[str, Any]

# ------------------------------------------------------------------ parsing


def unq(v: Any) -> Any:
    """hcl2 keeps string literals quoted ('"x"'); strip one pair of outer quotes."""
    if isinstance(v, str) and len(v) >= 2 and v[0] == v[-1] == '"':
        return v[1:-1]
    return v


def norm(v: Any) -> Any:
    """Recursively unquote keys and values and drop parser metadata."""
    if isinstance(v, dict):
        return {unq(k): norm(x) for k, x in v.items() if not str(k).startswith("__")}
    if isinstance(v, list):
        return [norm(x) for x in v]
    return unq(v)


@cache
def parsed() -> tuple[dict[tuple[str, str], Body], Body]:
    resources: dict[tuple[str, str], Body] = {}
    locals_: Body = {}
    for path in sorted(INFRA.glob("*.tf")):
        with path.open() as f:
            doc = hcl2.load(f)
        for block in doc.get("resource", []):
            for rtype, named in block.items():
                for name, body in named.items():
                    key = (unq(rtype), unq(name))
                    assert key not in resources, f"duplicate resource {key}"
                    resources[key] = norm(body)
        for block in doc.get("locals", []):
            for k, v in norm(block).items():
                assert k not in locals_, f"duplicate local {k}"
                locals_[k] = v
    return resources, locals_


def resources() -> dict[tuple[str, str], Body]:
    return parsed()[0]


def local(name: str) -> Any:
    return parsed()[1][name]


def body(rtype: str, name: str) -> Body:
    r = resources().get((rtype, name))
    assert r is not None, f"{rtype}.{name} not found"
    return r


def tf_text() -> str:
    return "\n".join(p.read_text() for p in sorted(INFRA.glob("*.tf")))


def test_parser_sees_the_resources() -> None:
    types = {t for t, _ in resources()}
    assert {"google_service_account", "google_secret_manager_secret"} <= types


# ------------------------------------------------------------------ forbidden


FORBIDDEN_PREFIXES = (
    "google_cloud_run",
    "google_cloudrun",
    "google_cloud_scheduler",
    "google_pubsub",
    "google_bigquery",
    "google_secret_manager_secret_version",
    "google_service_account_key",
)
FORBIDDEN_SUBSTRINGS = ("_acl", "access_control")


def test_no_scheduled_or_serving_resources_no_secret_values_no_keys() -> None:
    assert [t for t, _ in resources() if t.startswith(FORBIDDEN_PREFIXES)] == []


def test_no_acl_resources() -> None:
    assert [t for t, _ in resources() if any(s in t for s in FORBIDDEN_SUBSTRINGS)] == []


@pytest.mark.parametrize("principal", ["allUsers", "allAuthenticatedUsers"])
def test_no_public_principals(principal: str) -> None:
    assert principal not in tf_text()


# ------------------------------------------------------------------ IAM allowlist

IAM_RE = re.compile(r"^google_.*_iam_")

ALLOWED_IAM = {
    ("google_secret_manager_secret_iam_member", "reader"),
    ("google_project_iam_member", "firestore_db"),
    ("google_storage_bucket_iam_member", "audit"),
}

SA_MEMBER = "serviceAccount:${google_service_account.sa[each.value.sa].email}"

EXPECTED_IAM_BODIES: dict[tuple[str, str], Body] = {
    ("google_secret_manager_secret_iam_member", "reader"): {
        "for_each": "${local.secrets}",
        "secret_id": "${google_secret_manager_secret.secret[each.key].secret_id}",
        "role": "roles/secretmanager.secretAccessor",
        "member": "serviceAccount:${google_service_account.sa[each.value].email}",
    },
    ("google_project_iam_member", "firestore_db"): {
        "for_each": "${local.firestore_access}",
        "project": "${var.project_id}",
        "role": "${each.value.role}",
        "member": SA_MEMBER,
        "condition": [
            {
                "title": "only-${each.value.db}-db",
                "description": "Firestore access limited to the "
                "${local.firestore_dbs[each.value.db]} database",
                "expression": 'resource.name == \\"projects/${var.project_id}/databases/'
                '${local.firestore_dbs[each.value.db]}\\"',
            }
        ],
        "depends_on": ["${google_firestore_database.safety}"],
    },
    ("google_storage_bucket_iam_member", "audit"): {
        "for_each": "${local.audit_bucket_access}",
        "bucket": '${each.value.bucket == "log" ? google_storage_bucket.audit_log.name '
        ": google_storage_bucket.audit_head.name}",
        "role": "${each.value.role}",
        "member": SA_MEMBER,
    },
}


def test_every_iam_resource_is_on_the_allowlist() -> None:
    """Any new google_*_iam_* resource (member, binding, policy, any service) fails."""
    iam = {k for k in resources() if IAM_RE.match(k[0])}
    assert iam == ALLOWED_IAM


def test_iam_regex_catches_every_iam_kind() -> None:
    for t in (
        "google_project_iam_binding",
        "google_project_iam_policy",
        "google_storage_bucket_iam_policy",
        "google_service_account_iam_member",
        "google_firestore_database_iam_member",
        "google_organization_iam_member",
    ):
        assert IAM_RE.match(t)


@pytest.mark.parametrize("key", sorted(EXPECTED_IAM_BODIES))
def test_iam_resource_bodies_are_pinned_exactly(key: tuple[str, str]) -> None:
    assert body(*key) == EXPECTED_IAM_BODIES[key]


def test_firestore_condition_has_no_escape_hatch() -> None:
    (cond,) = body("google_project_iam_member", "firestore_db")["condition"]
    expr = cond["expression"]
    for bad in ("||", "true", "!", "startsWith", "matches", "&&"):
        assert bad not in expr
    assert expr.count("==") == 1


# ------------------------------------------------------------------ grant maps

EXPECTED_SECRETS = {
    "alpaca-paper-key-id": "svc-executor",
    "alpaca-paper-secret-key": "svc-executor",
    "alpaca-data-key-id": "svc-ingest",
    "alpaca-data-secret-key": "svc-ingest",
    "kestrel-slack-alerts-webhook": "svc-alerts",
}

EXPECTED_FIRESTORE_DBS = {"control": "kestrel-control", "runtime": "kestrel-runtime"}

EXPECTED_FIRESTORE_ACCESS = {
    "orchestrator-runtime-user": {
        "sa": "orchestrator",
        "role": "roles/datastore.user",
        "db": "runtime",
    },
    "orchestrator-control-viewer": {
        "sa": "orchestrator",
        "role": "roles/datastore.viewer",
        "db": "control",
    },
    "ops-control-viewer": {"sa": "svc-ops", "role": "roles/datastore.viewer", "db": "control"},
}

EXPECTED_AUDIT_ACCESS = {
    "orchestrator-creator": {
        "bucket": "log",
        "sa": "orchestrator",
        "role": "roles/storage.objectCreator",
    },
    "orchestrator-viewer": {
        "bucket": "log",
        "sa": "orchestrator",
        "role": "roles/storage.objectViewer",
    },
    "governance-viewer": {
        "bucket": "log",
        "sa": "governance",
        "role": "roles/storage.objectViewer",
    },
    "governance-head-user": {
        "bucket": "head",
        "sa": "governance",
        "role": "roles/storage.objectUser",
    },
    "orchestrator-head-ro": {
        "bucket": "head",
        "sa": "orchestrator",
        "role": "roles/storage.objectViewer",
    },
}


def test_each_secret_has_exactly_the_expected_single_reader() -> None:
    assert local("secrets") == EXPECTED_SECRETS


def test_trading_keys_readable_only_by_executor() -> None:
    readers = {r for n, r in local("secrets").items() if n.startswith("alpaca-paper-")}
    assert readers == {"svc-executor"}


def test_alerts_sa_reads_only_the_webhook_and_has_no_other_grant() -> None:
    assert {n for n, r in local("secrets").items() if r == "svc-alerts"} == {
        "kestrel-slack-alerts-webhook"
    }
    assert "svc-alerts" not in {v["sa"] for v in EXPECTED_FIRESTORE_ACCESS.values()}
    assert "svc-alerts" not in {v["sa"] for v in EXPECTED_AUDIT_ACCESS.values()}


def test_no_live_secret_names() -> None:
    assert not [n for n in local("secrets") if "live" in n]


def test_firestore_databases_are_pinned() -> None:
    assert local("firestore_dbs") == EXPECTED_FIRESTORE_DBS
    names = {body("google_firestore_database", "safety")["for_each"]}
    assert names == {"${local.firestore_dbs}"}


def test_firestore_grants_are_exactly_the_expected_ones() -> None:
    access = local("firestore_access")
    assert access == EXPECTED_FIRESTORE_ACCESS
    # Nobody but the owner can write the control database (kill switches, decisions).
    assert all(
        g["role"] == "roles/datastore.viewer" for g in access.values() if g["db"] == "control"
    )


def test_audit_bucket_grants_are_exactly_the_expected_ones() -> None:
    access = local("audit_bucket_access")
    assert access == EXPECTED_AUDIT_ACCESS
    log_roles = {g["role"] for g in access.values() if g["bucket"] == "log"}
    assert log_roles <= {"roles/storage.objectCreator", "roles/storage.objectViewer"}
    head_writers = {
        g["sa"]
        for g in access.values()
        if g["bucket"] == "head" and g["role"] != "roles/storage.objectViewer"
    }
    assert head_writers == {"governance"}


def test_project_iam_needs_a_condition_on_every_member() -> None:
    for (t, n), b in resources().items():
        if t == "google_project_iam_member":
            assert b.get("condition"), f"{t}.{n} has no condition"


# ------------------------------------------------------------------ protection

BUCKETS = ("research_lake", "audit_log", "audit_head")


@pytest.mark.parametrize("name", BUCKETS)
def test_buckets_prevent_destroy_and_stay_private(name: str) -> None:
    b = body("google_storage_bucket", name)
    assert b["lifecycle"] == [{"prevent_destroy": True}]
    assert b["force_destroy"] is False
    assert b["uniform_bucket_level_access"] is True
    assert b["public_access_prevention"] == "enforced"


def test_every_bucket_is_covered() -> None:
    assert {n for t, n in resources() if t == "google_storage_bucket"} == set(BUCKETS)


def test_audit_log_retention_unlocked_90_days_and_30_day_soft_delete() -> None:
    assert local("audit_retention_seconds") == "${90 * 24 * 60 * 60}"
    assert local("audit_soft_delete_seconds") == "${30 * 24 * 60 * 60}"
    b = body("google_storage_bucket", "audit_log")
    assert b["retention_policy"] == [
        {"retention_period": "${local.audit_retention_seconds}", "is_locked": False}
    ]  # lock decision is before Phase 11
    assert b["soft_delete_policy"] == [
        {"retention_duration_seconds": "${local.audit_soft_delete_seconds}"}
    ]
    assert "lifecycle_rule" not in b  # nothing deletes audit entries


def test_audit_head_is_versioned() -> None:
    assert body("google_storage_bucket", "audit_head")["versioning"] == [{"enabled": True}]


@pytest.mark.parametrize("name", ["default", "safety"])
def test_firestore_databases_are_delete_protected(name: str) -> None:
    b = body("google_firestore_database", name)
    assert b["delete_protection_state"] == "DELETE_PROTECTION_ENABLED"
    assert b["deletion_policy"] == "ABANDON"


def test_secrets_have_deletion_protection() -> None:
    b = body("google_secret_manager_secret", "secret")
    assert b["deletion_protection"] is True
    assert b["for_each"] == "${local.secrets}"


EXPECTED_APIS = [
    "cloudresourcemanager.googleapis.com",
    "iam.googleapis.com",
    "firestore.googleapis.com",
    "storage.googleapis.com",
    "secretmanager.googleapis.com",
    "monitoring.googleapis.com",
    "logging.googleapis.com",
    "policytroubleshooter.googleapis.com",
]


def test_enabled_apis_are_exactly_the_expected_ones() -> None:
    listed = ", ".join(f'"{a}"' for a in EXPECTED_APIS)
    assert local("apis") == f"${{toset([{listed}])}}"


def test_scheduler_and_run_apis_not_enabled() -> None:
    apis = local("apis")
    assert "cloudscheduler.googleapis.com" not in apis
    assert "run.googleapis.com" not in apis


def test_research_lake_deletes_only_noncurrent_versions_after_30_days() -> None:
    b = body("google_storage_bucket", "research_lake")
    assert b["lifecycle_rule"] == [
        {
            "condition": [{"days_since_noncurrent_time": 30, "with_state": "ARCHIVED"}],
            "action": [{"type": "Delete"}],
        }
    ]
    assert b["versioning"] == [{"enabled": True}]
