"""Static guard on infra/*.tf for the minimal Phase 3A footprint.

Text-based (no HCL parser dependency, and no terraform is run here). It checks:
- nothing that runs on a schedule or serves traffic (Scheduler, Cloud Run, Pub/Sub,
  BigQuery) until Phase 3B,
- no secret values (secret versions) in Terraform,
- no project-level or authoritative IAM; the only IAM is per-secret members,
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
    "google_project_iam",
    "google_organization_iam",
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


def test_only_iam_is_per_secret_member() -> None:
    iam = {t for t in _resource_types() if "_iam_" in t}
    assert iam == {"google_secret_manager_secret_iam_member"}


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
