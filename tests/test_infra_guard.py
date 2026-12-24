"""Static guard on infra/*.tf, parsed as HCL (python-hcl2), so formatting, key order
or line breaks cannot slip a change past it. No terraform is run here.

It pins:
- the exact set of IAM resources (any new google_*_iam_* resource fails),
- each IAM resource's for_each, role, member and condition expression, exactly,
- the exact grant maps they iterate over (secrets, Firestore, audit buckets) and
  the database names the Firestore grants target,
- no ACL resources, no service account keys, no allUsers/allAuthenticatedUsers,
- no Cloud Run services; jobs and schedules are pinned in test_infra_forecast_guard.py,
- no secret values, no live secret names,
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


def _docs() -> list[Any]:
    out = []
    for path in sorted(INFRA.glob("*.tf")):
        with path.open() as f:
            out.append(hcl2.load(f))
    return out


def data_body(dtype: str, name: str) -> Body:
    for doc in _docs():
        for block in doc.get("data", []):
            for t, named in block.items():
                for n, b in named.items():
                    if (unq(t), unq(n)) == (dtype, name):
                        return norm(b)  # type: ignore[no-any-return]
    raise AssertionError(f"data {dtype}.{name} not found")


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
    "google_cloud_run_service",
    "google_cloud_run_v2_service",
    "google_cloud_run_v2_worker_pool",
    "google_cloud_run_domain_mapping",
    "google_cloudrun",
    "google_cloudbuild",  # no triggers: the owner starts builds
    "google_cloudfunctions",
    "google_compute",
    "google_bigquery",
    "google_secret_manager_secret_version",
    "google_service_account_key",
    "google_storage_hmac_key",
    "google_iam_workload_identity",
)
FORBIDDEN_SUBSTRINGS = ("_acl", "access_control")


def test_no_serving_resources_no_secret_values_no_keys() -> None:
    assert [t for t, _ in resources() if t.startswith(FORBIDDEN_PREFIXES)] == []


def test_every_resource_type_is_known_and_nothing_hides_outside_the_files_read() -> None:
    assert {t for t, _ in resources() if not IAM_RE.match(t)} == {
        "google_artifact_registry_repository", "google_cloud_run_v2_job",
        "google_cloud_scheduler_job", "google_firestore_database",
        "google_monitoring_alert_policy", "google_monitoring_notification_channel",
        "google_project_service", "google_pubsub_subscription", "google_pubsub_topic",
        "google_secret_manager_secret", "google_service_account", "google_storage_bucket",
    }  # fmt: skip
    assert not list(INFRA.rglob("*.tf.json"))
    assert {p.parent for p in INFRA.rglob("*.tf") if ".terraform" not in p.parts} == {INFRA}
    blocks = {k for doc in _docs() for k in doc if not k.startswith("__")}
    assert blocks == {"terraform", "provider", "variable", "locals", "resource", "data",
                      "output", "moved", "removed"}  # fmt: skip  # no module, no import
    providers = {unq(k) for doc in _docs() for b in doc.get("provider", []) for k in b}
    assert providers == {"google"}


def test_no_acl_resources() -> None:
    assert [t for t, _ in resources() if any(s in t for s in FORBIDDEN_SUBSTRINGS)] == []


@pytest.mark.parametrize("principal", ["allUsers", "allAuthenticatedUsers"])
def test_no_public_principals(principal: str) -> None:
    assert principal not in tf_text()


# ------------------------------------------------------------------ IAM allowlist

IAM_RE = re.compile(r"^google_(.*_)?iam_")

ALLOWED_IAM = {
    ("google_secret_manager_secret_iam_member", "reader"),
    ("google_project_iam_member", "firestore_db"),
    ("google_storage_bucket_iam_member", "audit_log"),
    # Phase 4E (infra/governance.tf)
    ("google_storage_bucket_iam_policy", "sealed"),  # authoritative (4E)
    ("google_storage_bucket_iam_member", "research_lake_reader"),
    ("google_pubsub_topic_iam_member", "submit"),
    ("google_pubsub_subscription_iam_member", "drain"),
    ("google_service_account_iam_member", "owner_impersonation"),
    ("google_pubsub_topic_iam_member", "dead_letter_forward"),
    ("google_pubsub_subscription_iam_member", "dead_letter_ack"),
    ("google_project_iam_audit_config", "storage_data_access"),
    # Phase 5A.2b (infra/forecast.tf)
    ("google_storage_bucket_iam_policy", "forward"),
    ("google_pubsub_topic_iam_member", "forecast_publish"),
    ("google_pubsub_subscription_iam_member", "forecast_drain"),
    ("google_pubsub_topic_iam_member", "forecast_dead_letter_forward"),
    ("google_pubsub_subscription_iam_member", "forecast_dead_letter_ack"),
    ("google_storage_bucket_iam_member", "build_source_reader"),
    ("google_artifact_registry_repository_iam_member", "build_push"),
    ("google_project_iam_member", "build_logs"),
    ("google_cloud_run_v2_job_iam_member", "scheduler"),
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
    ("google_storage_bucket_iam_member", "audit_log"): {
        "for_each": "${local.audit_bucket_access}",
        "bucket": "${google_storage_bucket.audit_log.name}",
        "role": "${each.value.role}",
        "member": SA_MEMBER,
        "dynamic": [
            {
                "condition": {
                    "for_each": '${each.value.prefix == "" ? [] : [each.value.prefix]}',
                    "content": [
                        {
                            "title": 'only-${trimsuffix(condition.value, "/")}-prefix',
                            "description": "Create only under ${condition.value} in the audit log",
                            "expression": 'resource.name.startsWith(\\"projects/_/buckets/'
                            '${google_storage_bucket.audit_log.name}/objects/${condition.value}\\")',
                        }
                    ],
                }
            }
        ],
    },
    ("google_storage_bucket_iam_policy", "sealed"): {
        "for_each": "${local.sealed_bucket_grants}",
        "bucket": "${local.sealed_buckets[each.key]}",
        "policy_data": "${data.google_iam_policy.sealed[each.key].policy_data}",
        "depends_on": ["${google_service_account.sa}"],
    },
    ("google_storage_bucket_iam_member", "research_lake_reader"): {
        "for_each": "${local.research_lake_readers}",
        "bucket": "${google_storage_bucket.research_lake.name}",
        "role": "roles/storage.objectViewer",
        "member": "serviceAccount:${google_service_account.sa[each.value].email}",
    },
    ("google_pubsub_topic_iam_member", "submit"): {
        "for_each": "${local.research_identities}",
        "topic": "${google_pubsub_topic.submissions.name}",
        "role": "roles/pubsub.publisher",
        "member": "serviceAccount:${google_service_account.sa[each.value].email}",
    },
    ("google_pubsub_subscription_iam_member", "drain"): {
        "subscription": "${google_pubsub_subscription.submissions_governance.name}",
        "role": "roles/pubsub.subscriber",
        "member": 'serviceAccount:${google_service_account.sa["governance"].email}',
    },
    ("google_service_account_iam_member", "owner_impersonation"): {
        "for_each": "${local.impersonation_targets}",
        "service_account_id": "${google_service_account.sa[each.value].name}",
        "role": "roles/iam.serviceAccountTokenCreator",
        "member": "${var.owner_member}",
    },
    ("google_pubsub_topic_iam_member", "dead_letter_forward"): {
        "topic": "${google_pubsub_topic.submissions_dead.name}",
        "role": "roles/pubsub.publisher",
        "member": "${local.pubsub_service_agent}",
    },
    ("google_pubsub_subscription_iam_member", "dead_letter_ack"): {
        "subscription": "${google_pubsub_subscription.submissions_governance.name}",
        "role": "roles/pubsub.subscriber",
        "member": "${local.pubsub_service_agent}",
    },
    ("google_project_iam_audit_config", "storage_data_access"): {
        "project": "${var.project_id}",
        "service": "storage.googleapis.com",
        "audit_log_config": [{"log_type": "DATA_READ"}, {"log_type": "DATA_WRITE"}],
    },
    ("google_storage_bucket_iam_policy", "forward"): {
        "bucket": "${google_storage_bucket.forward.name}",
        "policy_data": "${data.google_iam_policy.forward.policy_data}",
        "depends_on": ["${google_service_account.sa}"],
    },
    ("google_pubsub_topic_iam_member", "forecast_publish"): {
        "topic": "${google_pubsub_topic.forecasts.name}",
        "role": "roles/pubsub.publisher",
        "member": 'serviceAccount:${google_service_account.sa["forecaster"].email}',
    },
    ("google_pubsub_subscription_iam_member", "forecast_drain"): {
        "subscription": "${google_pubsub_subscription.forecasts_governance.name}",
        "role": "roles/pubsub.subscriber",
        "member": 'serviceAccount:${google_service_account.sa["governance"].email}',
    },
    ("google_pubsub_topic_iam_member", "forecast_dead_letter_forward"): {
        "topic": "${google_pubsub_topic.forecasts_dead.name}",
        "role": "roles/pubsub.publisher",
        "member": "${local.pubsub_service_agent}",
    },
    ("google_pubsub_subscription_iam_member", "forecast_dead_letter_ack"): {
        "subscription": "${google_pubsub_subscription.forecasts_governance.name}",
        "role": "roles/pubsub.subscriber",
        "member": "${local.pubsub_service_agent}",
    },
    ("google_storage_bucket_iam_member", "build_source_reader"): {
        "bucket": "${google_storage_bucket.build_source.name}",
        "role": "roles/storage.objectViewer",
        "member": 'serviceAccount:${google_service_account.sa["build"].email}',
    },
    ("google_artifact_registry_repository_iam_member", "build_push"): {
        "location": "${google_artifact_registry_repository.jobs.location}",
        "repository": "${google_artifact_registry_repository.jobs.name}",
        "role": "roles/artifactregistry.writer",
        "member": 'serviceAccount:${google_service_account.sa["build"].email}',
    },
    ("google_project_iam_member", "build_logs"): {
        "project": "${var.project_id}",
        "role": "roles/logging.logWriter",
        "member": 'serviceAccount:${google_service_account.sa["build"].email}',
    },
    ("google_cloud_run_v2_job_iam_member", "scheduler"): {
        "for_each": "${local.deployed_forecast_jobs}",
        "name": "${google_cloud_run_v2_job.forecast[each.key].name}",
        "location": "${var.region}",
        "role": "roles/run.invoker",
        "member": 'serviceAccount:${google_service_account.sa["scheduler"].email}',
    },
}


def test_every_allowed_iam_resource_has_a_pinned_body() -> None:
    assert set(EXPECTED_IAM_BODIES) == ALLOWED_IAM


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
        "google_iam_deny_policy",
        "google_iam_workload_identity_pool",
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
    **{
        f"{name}-control-viewer": {"sa": sa, "role": "roles/datastore.viewer", "db": "control"}
        for name, sa in (
            ("governance", "governance"),
            ("forecaster", "forecaster"),
            ("ingest", "svc-ingest"),
            ("alerts", "svc-alerts"),
        )
    },
}

EXPECTED_AUDIT_ACCESS = {
    "orchestrator-creator": {
        "bucket": "log",
        "sa": "orchestrator",
        "role": "roles/storage.objectCreator",
        "prefix": "entries/",
    },
    "orchestrator-viewer": {
        "bucket": "log",
        "sa": "orchestrator",
        "role": "roles/storage.objectViewer",
        "prefix": "",
    },
    "governance-viewer": {
        "bucket": "log",
        "sa": "governance",
        "role": "roles/storage.objectViewer",
        "prefix": "",
    },
    "governance-creator": {  # 4E: governance ledger appends are mirrored to the audit log
        "bucket": "log",
        "sa": "governance",
        "role": "roles/storage.objectCreator",
        "prefix": "governance/",
    },
}


def test_each_secret_has_exactly_the_expected_single_reader() -> None:
    assert local("secrets") == EXPECTED_SECRETS


def test_trading_keys_readable_only_by_executor() -> None:
    readers = {r for n, r in local("secrets").items() if n.startswith("alpaca-paper-")}
    assert readers == {"svc-executor"}


def test_alerts_sa_reads_only_the_webhook_and_the_kill_switches() -> None:
    assert {n for n, r in local("secrets").items() if r == "svc-alerts"} == {
        "kestrel-slack-alerts-webhook"
    }
    firestore = [v for v in EXPECTED_FIRESTORE_ACCESS.values() if v["sa"] == "svc-alerts"]
    assert firestore == [{"sa": "svc-alerts", "role": "roles/datastore.viewer", "db": "control"}]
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
    assert {g["bucket"] for g in access.values()} == {"log"}  # head: sealed policy
    log_roles = {g["role"] for g in access.values()}
    assert log_roles <= {"roles/storage.objectCreator", "roles/storage.objectViewer"}
    head = local("sealed_bucket_grants")["head"]
    writers = {sa for role, sas in head.items() if role != "roles/storage.objectViewer"
               for sa in sas}  # fmt: skip
    assert writers == {"governance"}


def test_project_iam_needs_a_condition_on_every_member() -> None:
    for (t, n), b in resources().items():
        if (t, n) == ("google_project_iam_member", "build_logs"):
            continue  # write-only build logs; body pinned above (Phase 5A.2b)
        if t == "google_project_iam_member":
            assert b.get("condition"), f"{t}.{n} has no condition"


# ------------------------------------------------------------------ protection

BUCKETS = ("research_lake", "audit_log", "audit_head", "governance_ledger", "holdout",
           "forward", "build_source")  # fmt: skip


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
    "pubsub.googleapis.com",
    "run.googleapis.com",
    "cloudscheduler.googleapis.com",
    "artifactregistry.googleapis.com",
    "cloudbuild.googleapis.com",
]


def test_enabled_apis_are_exactly_the_expected_ones() -> None:
    listed = ", ".join(f'"{a}"' for a in EXPECTED_APIS)
    assert local("apis") == f"${{toset([{listed}])}}"


def test_research_lake_deletes_only_noncurrent_versions_after_30_days() -> None:
    b = body("google_storage_bucket", "research_lake")
    assert b["lifecycle_rule"] == [
        {
            "condition": [{"days_since_noncurrent_time": 30, "with_state": "ARCHIVED"}],
            "action": [{"type": "Delete"}],
        }
    ]
    assert b["versioning"] == [{"enabled": True}]


# ------------------------------------------------------------------ Phase 4E: governance wall

EXPECTED_SEALED_GRANTS = {
    "ledger": {"roles/storage.objectCreator": ["governance"],
               "roles/storage.objectViewer": ["governance"]},
    "holdout": {"roles/storage.objectViewer": ["promotion"]},
    "head": {"roles/storage.objectUser": ["governance"],
             "roles/storage.objectViewer": ["orchestrator"]},
}  # fmt: skip
RESEARCH = {"team-research", "svc-research"}


def test_sealed_bucket_grants_are_exactly_the_expected_ones() -> None:
    assert local("sealed_bucket_grants") == EXPECTED_SEALED_GRANTS
    assert local("sealed_buckets") == {
        "ledger": "${google_storage_bucket.governance_ledger.name}",
        "holdout": "${google_storage_bucket.holdout.name}",
        "head": "${google_storage_bucket.audit_head.name}",
    }


def test_sealed_policies_keep_only_project_owner_and_explicit_grants() -> None:
    """Owner (4E): Google's projectViewer/projectEditor convenience bindings are
    removed from the ledger, holdout and audit-head buckets; the policy is
    authoritative, so only these bindings exist."""
    pol = data_body("google_iam_policy", "sealed")
    assert pol["for_each"] == "${local.sealed_bucket_grants}"
    assert pol["binding"] == [
        {"role": "roles/storage.legacyBucketOwner", "members": ["projectOwner:${var.project_id}"]},
        {"role": "roles/storage.legacyObjectOwner", "members": ["projectOwner:${var.project_id}"]},
    ]
    assert pol["dynamic"] == [{"binding": {
        "for_each": "${each.value}",
        "content": [{"role": "${binding.key}",
                     "members": "${[for sa in binding.value : local.sa_member[sa]]}"}],
    }}]  # fmt: skip
    text = tf_text()
    for convenience in ("projectViewer:", "projectEditor:", "legacyBucketReader",
                        "legacyObjectReader"):  # fmt: skip
        assert convenience not in text, convenience
    # Nothing else may grant on the sealed buckets (a member would fight the policy).
    for (t, n), b in resources().items():
        if t.startswith("google_storage_bucket_iam_") and (t, n) != (
            "google_storage_bucket_iam_policy", "sealed"):  # fmt: skip
            assert not {"governance_ledger", "holdout", "audit_head"} & set(
                re.findall(r"google_storage_bucket\.(\w+)\.name", str(b.get("bucket")))
            ), (t, n)


PROJECT = "kestrel-agent-518402"


def _sealed_policy(bucket: str) -> list[tuple[str, list[str]]]:
    """The policy Terraform sends for one sealed bucket, worked out from the .tf files."""
    template = local("sa_member")
    assert template == (
        "${{for k in keys(local.service_accounts) : k => "
        '"serviceAccount:${var.name_prefix}-${k}@${var.project_id}.iam.gserviceaccount.com"}}'
    )
    pol = data_body("google_iam_policy", "sealed")
    out = [(b["role"], [m.replace("${var.project_id}", PROJECT) for m in b["members"]])
           for b in pol["binding"]]  # fmt: skip
    prefix = body_var("name_prefix")["default"]
    for role, sas in local("sealed_bucket_grants")[bucket].items():
        assert set(sas) <= set(local("service_accounts"))
        out.append((role, [f"serviceAccount:{prefix}-{sa}@{PROJECT}.iam.gserviceaccount.com"
                           for sa in sas]))  # fmt: skip
    return sorted(out)


def _sa(name: str) -> str:
    return f"serviceAccount:kst-{name}@{PROJECT}.iam.gserviceaccount.com"


OWNER_ROLES = [
    ("roles/storage.legacyBucketOwner", [f"projectOwner:{PROJECT}"]),
    ("roles/storage.legacyObjectOwner", [f"projectOwner:{PROJECT}"]),
]


@pytest.mark.parametrize(("bucket", "grants"), [
    ("holdout", [("roles/storage.objectViewer", [_sa("promotion")])]),
    ("head", [("roles/storage.objectUser", [_sa("governance")]),
              ("roles/storage.objectViewer", [_sa("orchestrator")])]),
    ("ledger", [("roles/storage.objectCreator", [_sa("governance")]),
                ("roles/storage.objectViewer", [_sa("governance")])]),
])  # fmt: skip
def test_sealed_policies_are_unchanged_from_the_live_ones(
    bucket: str, grants: list[tuple[str, list[str]]]
) -> None:
    """The live policies as the owner's plan of 2026-12-23 showed them. Written out in
    full on purpose: changing one is an owner decision."""
    assert _sealed_policy(bucket) == OWNER_ROLES + grants


@pytest.mark.parametrize("name", ["sealed", "forward"])
def test_bucket_policies_are_known_at_plan_time(name: str) -> None:
    """A policy that refers to a managed resource is deferred to apply when that resource
    has any pending change, so the owner could not see in the plan what it becomes."""
    text, seen = str(data_body("google_iam_policy", name)), set[str]()
    assert "depends_on" not in text
    while new := set(re.findall(r"\blocal\.(\w+)", text)) - seen:
        seen |= new
        text += "".join(str(local(n)) for n in sorted(new))
    assert "sa_member" in seen
    assert not re.findall(r"\b(?:google_\w+|data|module)\.\w+", text)


def test_the_migration_forgets_old_grants_without_revoking_them() -> None:
    removed = [b for doc in _docs() for b in doc.get("removed", [])]
    froms = {norm(b)["from"] for b in removed}
    assert froms == {"${google_storage_bucket_iam_member.governance}",
                     "${google_storage_bucket_iam_member.audit}"}  # fmt: skip
    assert all(norm(b)["lifecycle"] == [{"destroy": False}] for b in removed)


def test_only_governance_writes_the_ledger_and_only_promotion_reads_the_holdout() -> None:
    g = local("sealed_bucket_grants")
    assert g["ledger"] == {
        "roles/storage.objectCreator": ["governance"],
        "roles/storage.objectViewer": ["governance"],
    }  # no overwrite/delete
    assert g["holdout"] == {"roles/storage.objectViewer": ["promotion"]}


def test_promotion_has_no_other_grant_anywhere() -> None:
    assert "promotion" not in {v["sa"] for v in local("audit_bucket_access").values()}
    sealed = local("sealed_bucket_grants")
    assert [b for b, g in sealed.items() for sas in g.values() if "promotion" in sas] == ["holdout"]
    assert "promotion" not in {v["sa"] for v in local("firestore_access").values()}
    assert "promotion" not in set(local("secrets").values())
    assert "promotion" not in local("research_identities")


def test_research_identities_hold_no_governance_audit_or_holdout_grant() -> None:
    for grants in ("audit_bucket_access", "firestore_access"):
        assert not RESEARCH & {v["sa"] for v in local(grants).values()}, grants
    sealed = local("sealed_bucket_grants")
    assert not RESEARCH & {sa for g in sealed.values() for sas in g.values() for sa in sas}
    assert not RESEARCH & set(local("secrets").values())
    assert local("research_identities") == '${toset(["team-research", "svc-research"])}'


def test_research_lake_read_is_off_until_the_owner_flips_it() -> None:
    assert local("research_lake_readers") == (
        "${var.grant_research_lake_read ? local.research_identities : toset([])}"
    )
    assert body_var("grant_research_lake_read")["default"] is False


def test_impersonation_only_for_the_owner_and_research_only_during_the_wall_test() -> None:
    # No standing TokenCreator for the owner on ANY SA (owner, 4E): governance and
    # promotion are granted just in time (RUNBOOK); research and the orchestrator
    # only while wall_test is true.
    assert local("impersonation_targets") == (
        '${(var.owner_member == "" || !var.wall_test) ? toset([]) : setunion('
        'toset(["orchestrator"]), local.research_identities)}'
    )
    assert body_var("wall_test")["default"] is False
    assert body_var("owner_member")["default"] == ""
    # a human only: the validation refuses service accounts and groups
    assert "^user:" in str(body_var("owner_member")["validation"])


def test_pubsub_is_the_two_queues_and_their_dead_letters_only() -> None:
    ps = {k for k in resources() if k[0].startswith("google_pubsub") and "_iam_" not in k[0]}
    assert ps == {("google_pubsub_topic", "submissions"),
                  ("google_pubsub_subscription", "submissions_governance"),
                  ("google_pubsub_topic", "submissions_dead"),
                  ("google_pubsub_subscription", "submissions_dead_hold"),
                  ("google_pubsub_topic", "forecasts"),
                  ("google_pubsub_subscription", "forecasts_governance"),
                  ("google_pubsub_topic", "forecasts_dead"),
                  ("google_pubsub_subscription", "forecasts_dead_hold")}  # fmt: skip
    for name in ("submissions_governance", "submissions_dead_hold", "forecasts_governance",
                 "forecasts_dead_hold"):  # fmt: skip
        sub = body("google_pubsub_subscription", name)
        for forbidden in ("push_config", "bigquery_config", "cloud_storage_config"):
            assert forbidden not in sub
    sub = body("google_pubsub_subscription", "submissions_governance")
    assert sub["topic"] == "${google_pubsub_topic.submissions.id}"
    assert sub["dead_letter_policy"] == [{
        "dead_letter_topic": "${google_pubsub_topic.submissions_dead.id}",
        "max_delivery_attempts": "${local.submissions_max_delivery_attempts}",
    }]  # fmt: skip
    assert sub["retry_policy"] == [{"minimum_backoff": "60s", "maximum_backoff": "600s"}]
    assert "dead_letter_policy" not in body("google_pubsub_subscription", "submissions_dead_hold")
    assert local("pubsub_service_agent") == (
        "serviceAccount:service-${data.google_project.this.number}"
        "@gcp-sa-pubsub.iam.gserviceaccount.com"
    )


def test_governance_alerts_watch_dead_letters_and_a_stalled_drain() -> None:
    dead = body("google_monitoring_alert_policy", "submissions_dead_letter")
    behind = body("google_monitoring_alert_policy", "submissions_drain_behind")
    assert "submissions_dead_hold.name" in str(dead["conditions"])
    assert "num_undelivered_messages" in str(dead["conditions"])
    assert "submissions_governance.name" in str(behind["conditions"])
    assert "oldest_unacked_message_age" in str(behind["conditions"])
    for b in (dead, behind):
        assert b["notification_channels"] == (
            "${google_monitoring_notification_channel.owner_email[*].name}"
        )
    ch = body("google_monitoring_notification_channel", "owner_email")
    assert ch["type"] == "email"
    assert ch["labels"] == {"email_address": "${var.alert_email}"}
    assert ch["count"] == '${nonsensitive(var.alert_email == "") ? 0 : 1}'
    v = body_var("alert_email")
    assert v["default"] == ""
    assert v["sensitive"] is True  # kept out of plan output; set only in tfvars


def test_an_alert_watches_project_roles_given_to_default_accounts() -> None:
    """F60. The filter is pinned whole: checked against the real 2026-12-23 log entries."""
    b = body("google_monitoring_alert_policy", "default_account_role")
    (cond,) = b["conditions"]
    (matched,) = cond["condition_matched_log"]
    delta = "protoPayload.serviceData.policyDelta.bindingDeltas"
    members = "|".join(f"{m}[.]gserviceaccount[.]com$"
                       for m in ("-compute@developer", "@cloudbuild", "@appspot"))  # fmt: skip
    assert matched["filter"].replace('\\"', '"') == " AND ".join((
        'log_id("cloudaudit.googleapis.com/activity")', 'resource.type="project"',
        'protoPayload.methodName=~"SetIamPolicy$"', f'{delta}.action="ADD"',
        f'{delta}.member=~"{members}"',
    ))  # fmt: skip
    assert "enabled" not in b
    assert b["alert_strategy"] == [
        {"notification_rate_limit": [{"period": "300s"}], "auto_close": "86400s"}
    ]
    assert b["notification_channels"] == (
        "${google_monitoring_notification_channel.owner_email[*].name}"
    )
    for account, hit in {
        "serviceAccount:1-compute@developer.gserviceaccount.com": True,
        "serviceAccount:1@cloudbuild.gserviceaccount.com": True,
        "serviceAccount:p@appspot.gserviceaccount.com": True,
        "serviceAccount:service-1@gcp-sa-cloudbuild.iam.gserviceaccount.com": False,
        "serviceAccount:kst-build@p.iam.gserviceaccount.com": False,
    }.items():
        assert bool(re.search(members, account)) is hit, account


def test_no_email_address_is_committed_in_terraform() -> None:
    import re as _re  # noqa: PLC0415

    addrs = _re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[a-z]{2,}", tf_text())
    assert [a for a in addrs if not a.endswith(".iam.gserviceaccount.com")] == []


def test_audit_log_creators_are_confined_to_their_own_prefix() -> None:
    creators = {k: v for k, v in local("audit_bucket_access").items()
                if v["role"] == "roles/storage.objectCreator"}  # fmt: skip
    assert {v["sa"]: v["prefix"] for v in creators.values()} == {
        "orchestrator": "entries/", "governance": "governance/"}  # fmt: skip


def test_governance_buckets_retain_365_days_unlocked_with_soft_delete() -> None:
    assert local("governance_retention_seconds") == "${365 * 24 * 60 * 60}"
    assert local("governance_soft_delete_seconds") == "${30 * 24 * 60 * 60}"
    for name in ("governance_ledger", "holdout", "forward"):
        b = body("google_storage_bucket", name)
        assert b["retention_policy"] == [
            {"retention_period": "${local.governance_retention_seconds}", "is_locked": False}
        ]  # lock decision is before Phase 11
        assert b["soft_delete_policy"] == [
            {"retention_duration_seconds": "${local.governance_soft_delete_seconds}"}
        ]
        assert b["versioning"] == [{"enabled": False}]
        assert "lifecycle_rule" not in b


def test_bucket_names_match_the_governance_store_config() -> None:
    import json  # noqa: PLC0415

    cfg = json.loads((INFRA.parent / "config" / "governance" / "stores.json").read_text())
    p = cfg["project"]
    assert body("google_storage_bucket", "governance_ledger")["name"] == (
        "${var.project_id}-kestrel-governance-ledger"
    )
    assert cfg["ledger_bucket"] == f"{p}-kestrel-governance-ledger"
    assert body("google_storage_bucket", "holdout")["name"] == "${var.project_id}-kestrel-holdout"
    assert cfg["holdout_bucket"] == f"{p}-kestrel-holdout"
    assert body("google_pubsub_topic", "submissions")["name"] == cfg["submissions_topic"]
    assert (
        body("google_pubsub_subscription", "submissions_governance")["name"]
        == (cfg["submissions_subscription"])
    )
    assert cfg["governance_sa"].startswith("kst-governance@")
    assert cfg["promotion_sa"].startswith("kst-promotion@")


def body_var(name: str) -> Body:
    for path in sorted(INFRA.glob("*.tf")):
        with path.open() as f:
            doc = hcl2.load(f)
        for block in doc.get("variable", []):
            for k, v in block.items():
                if unq(k) == name:
                    return norm(v)  # type: ignore[no-any-return]
    raise AssertionError(f"variable {name} not found")
