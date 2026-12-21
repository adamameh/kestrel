"""Static guard on infra/*.tf for the minimal Phase 3A footprint.

Text-based (no HCL parser dependency, and no terraform is run here). It checks:
- nothing that runs on a schedule or serves traffic (Scheduler, Cloud Run, Pub/Sub,
  BigQuery) until Phase 3B,
- no secret values (secret versions) in Terraform,
- no authoritative IAM; project-level members only for Firestore roles, each
  conditioned on exactly one named database (Phase 3C); otherwise per-secret and
  per-bucket members,
- each Alpaca secret is readable by exactly one service account, the expected one,
- no secret name refers to live trading (hard rule 1).
"""

from __future__ import annotations

import re
from pathlib import Path

INFRA = Path(__file__).resolve().parents[1] / "infra"

RESOURCE = re.compile(r'^\s*resource\s+"([^"]+)"\s+"([^"]+)"', re.MULTILINE)

FORBIDDEN_PREFIXES = (
    "google_cloud_run",
    "google_cloudrun",
    "google_cloud_scheduler",
    "google_pubsub",
    "google_bigquery",
    "google_project_iam_policy",
    "google_project_iam_binding",
    "google_project_iam_audit_config",
    "google_organization_iam",
    "google_storage_bucket_iam_policy",
    "google_storage_bucket_iam_binding",
    "google_secret_manager_secret_version",
)

EXPECTED_SECRET_READERS = {
    "alpaca-paper-key-id": "svc-executor",
    "alpaca-paper-secret-key": "svc-executor",
    "alpaca-data-key-id": "svc-ingest",
    "alpaca-data-secret-key": "svc-ingest",
}


def _tf_text() -> str:
    return "\n".join(p.read_text() for p in sorted(INFRA.glob("*.tf")))


def _resource_types() -> list[str]:
    return [m.group(1) for m in RESOURCE.finditer(_tf_text())]


def _secrets_map() -> dict[str, str]:
    text = (INFRA / "main.tf").read_text()
    block = re.search(r"^\s*secrets\s*=\s*\{(.*?)^\s*\}", text, re.MULTILINE | re.DOTALL)
    assert block, "locals.secrets map not found in infra/main.tf"
    return dict(re.findall(r'"([^"]+)"\s*=\s*"([^"]+)"', block.group(1)))


def test_resource_regex_finds_resources() -> None:
    types = _resource_types()
    assert "google_service_account" in types
    assert "google_secret_manager_secret" in types


def test_no_scheduled_or_serving_resources_and_no_secret_values() -> None:
    bad = [t for t in _resource_types() if t.startswith(FORBIDDEN_PREFIXES)]
    assert bad == []


def test_only_iam_is_per_resource_or_conditioned_member() -> None:
    iam = {t for t in _resource_types() if "_iam_" in t}
    assert iam == {
        "google_secret_manager_secret_iam_member",
        "google_storage_bucket_iam_member",
        "google_project_iam_member",
    }


def _block(rtype: str, name: str) -> str:
    text = _tf_text()
    m = re.search(
        rf'resource\s+"{rtype}"\s+"{name}"\s*\{{(.*?)^\}}', text, re.MULTILINE | re.DOTALL
    )
    assert m, f"{rtype}.{name} not found"
    return m.group(1)


def _locals_map(name: str) -> str:
    text = (INFRA / "safety_stores.tf").read_text()
    m = re.search(rf"^\s*{name}\s*=\s*\{{(.*?)^\s*\}}", text, re.MULTILINE | re.DOTALL)
    assert m, f"local {name} not found"
    return m.group(1)


def test_project_iam_is_only_conditioned_firestore_access() -> None:
    assert len(RESOURCE.findall(_tf_text())) > 0
    names = [n for t, n in RESOURCE.findall(_tf_text()) if t == "google_project_iam_member"]
    assert names == ["firestore_db"]
    body = _block("google_project_iam_member", "firestore_db")
    assert "for_each = local.firestore_access" in body
    assert re.search(r"condition\s*\{", body)
    assert "resource.name ==" in body
    assert "local.firestore_dbs[each.value.db]" in body


EXPECTED_FIRESTORE_ACCESS = {
    ("orchestrator", "roles/datastore.user", "runtime"),
    ("orchestrator", "roles/datastore.viewer", "control"),
    ("svc-ops", "roles/datastore.viewer", "control"),
}


def test_firestore_grants_are_exactly_the_expected_ones() -> None:
    rows = re.findall(
        r'sa\s*=\s*"([^"]+)",\s*role\s*=\s*"([^"]+)",\s*db\s*=\s*"([^"]+)"',
        _locals_map("firestore_access"),
    )
    assert set(rows) == EXPECTED_FIRESTORE_ACCESS
    assert len(rows) == len(EXPECTED_FIRESTORE_ACCESS)
    # Nobody but the owner can write the control database (kill switches, decisions).
    assert not [r for r in rows if r[2] == "control" and r[1] != "roles/datastore.viewer"]


EXPECTED_AUDIT_ACCESS = {
    ("log", "orchestrator", "roles/storage.objectCreator"),
    ("log", "orchestrator", "roles/storage.objectViewer"),
    ("log", "governance", "roles/storage.objectViewer"),
    ("head", "governance", "roles/storage.objectUser"),
    ("head", "orchestrator", "roles/storage.objectViewer"),
}


def test_audit_bucket_grants_never_allow_delete_on_the_log() -> None:
    rows = re.findall(
        r'bucket\s*=\s*"([^"]+)",\s*sa\s*=\s*"([^"]+)",\s*role\s*=\s*"([^"]+)"',
        _locals_map("audit_bucket_access"),
    )
    assert set(rows) == EXPECTED_AUDIT_ACCESS
    log_roles = {r[2] for r in rows if r[0] == "log"}
    assert log_roles <= {"roles/storage.objectCreator", "roles/storage.objectViewer"}
    head_writers = {r[1] for r in rows if r[0] == "head" and r[2] != "roles/storage.objectViewer"}
    assert head_writers == {"governance"}


def test_audit_log_bucket_has_unlocked_90_day_retention_and_is_private() -> None:
    text = (INFRA / "safety_stores.tf").read_text()
    assert re.search(r"audit_retention_seconds\s*=\s*90 \* 24 \* 60 \* 60", text)
    body = _block("google_storage_bucket", "audit_log")
    assert re.search(r"retention_period\s*=\s*local.audit_retention_seconds", body)
    assert re.search(r"is_locked\s*=\s*false", body)  # lock decision is before Phase 11
    assert 'public_access_prevention    = "enforced"' in body
    assert "force_destroy               = false" in body
    assert "lifecycle_rule" not in body  # nothing deletes audit entries


def test_named_databases_are_delete_protected() -> None:
    body = _block("google_firestore_database", "safety")
    assert 'delete_protection_state = "DELETE_PROTECTION_ENABLED"' in body
    assert 'deletion_policy         = "ABANDON"' in body


def test_each_secret_has_exactly_the_expected_single_reader() -> None:
    assert _secrets_map() == EXPECTED_SECRET_READERS


def test_trading_keys_readable_only_by_executor() -> None:
    readers = {r for n, r in _secrets_map().items() if n.startswith("alpaca-paper-")}
    assert readers == {"svc-executor"}


def test_secret_iam_uses_the_secrets_map() -> None:
    text = _tf_text()
    block = re.search(
        r'resource\s+"google_secret_manager_secret_iam_member"\s+"reader"\s*\{(.*?)^\}',
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert block
    body = block.group(1)
    assert "for_each = local.secrets" in body
    assert 'role      = "roles/secretmanager.secretAccessor"' in body
    assert "google_service_account.sa[each.value].email" in body


def test_no_live_secret_names() -> None:
    assert not [n for n in _secrets_map() if "live" in n]


def test_scheduler_and_run_apis_not_enabled() -> None:
    text = (INFRA / "main.tf").read_text()
    assert "cloudscheduler.googleapis.com" not in text
    assert "run.googleapis.com" not in text


def test_secrets_have_deletion_protection() -> None:
    text = (INFRA / "main.tf").read_text()
    block = re.search(
        r'resource\s+"google_secret_manager_secret"\s+"secret"\s*\{(.*?)^\}',
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert block
    assert re.search(r"^\s*deletion_protection\s*=\s*true\s*$", block.group(1), re.MULTILINE)


def _bucket_block() -> str:
    text = (INFRA / "main.tf").read_text()
    block = re.search(
        r'resource\s+"google_storage_bucket"\s+"research_lake"\s*\{(.*?)^\}',
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert block
    return block.group(1)


def test_research_lake_deletes_only_noncurrent_versions_after_30_days() -> None:
    body = _bucket_block()
    rules = re.findall(r"lifecycle_rule\s*\{(.*?)\n  \}", body, re.DOTALL)
    assert len(rules) == 1
    rule = rules[0]
    assert re.search(r"days_since_noncurrent_time\s*=\s*30\b", rule)
    assert re.search(r'with_state\s*=\s*"ARCHIVED"', rule)
    assert re.search(r'type\s*=\s*"Delete"', rule)
    # No age-based rule that could delete live objects.
    assert not re.search(r"^\s*age\s*=", rule, re.MULTILINE)


def test_research_lake_stays_private_and_versioned() -> None:
    body = _bucket_block()
    assert 'public_access_prevention    = "enforced"' in body
    assert "uniform_bucket_level_access = true" in body
    assert re.search(r"versioning\s*\{\s*enabled\s*=\s*true", body)
