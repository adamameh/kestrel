"""Static guard on the forecast jobs (infra/forecast.tf, infra/image), Phase 5A.2b.

Whoever controls the govern job controls the official ledger, so these pin: exactly four
jobs, each with its account, arguments, image and environment; an image chosen by digest
in Terraform only; nobody able to change or override a job; CI that deploys nothing; and
builds that run only as kst-build."""

from __future__ import annotations

import json
import re
from typing import Any

import yaml  # type: ignore[import-untyped]
from tests.test_infra_guard import INFRA, body, body_var, data_body, local, resources, tf_text

REPO = INFRA.parent
IMAGE = INFRA / "image"
WEEKDAYS, DAILY = "* * 1-5", "* * *"


def test_exactly_these_jobs_accounts_and_arguments() -> None:
    assert local("forecast_jobs") == {
        "ingest": {"sa": "svc-ingest", "args": ["scripts.forecast_cloud", "ingest"],
                   "schedule": f"*/10 13-17 {WEEKDAYS}"},
        "govern": {"sa": "governance", "args": ["scripts.governance_job", "forecast-govern"],
                   "schedule": f"3,13,23,33,43,53,58 13-17 {DAILY}"},
        "forecast": {"sa": "forecaster", "args": ["scripts.forecast_cloud", "forecast"],
                     "schedule": f"6-59/10 13-17 {WEEKDAYS}"},
        "digest": {"sa": "svc-alerts", "args": ["scripts.forecast_cloud", "digest"],
                   "schedule": f"9-59/10 13-17 {WEEKDAYS}"},
    }  # fmt: skip
    run = {k for k in resources() if k[0].startswith(("google_cloud_run", "google_cloud_sch"))}
    assert run == {("google_cloud_run_v2_job", "forecast"),
                   ("google_cloud_run_v2_job_iam_member", "scheduler"),
                   ("google_cloud_scheduler_job", "forecast")}  # fmt: skip


def test_job_image_and_environment_come_only_from_terraform() -> None:
    job = body("google_cloud_run_v2_job", "forecast")
    assert job["for_each"] == "${local.deployed_forecast_jobs}"
    assert job["deletion_protection"] is True
    assert set(job) == {"for_each", "name", "location", "deletion_protection", "template",
                        "labels", "depends_on"}  # fmt: skip
    assert "lifecycle" not in job  # no ignore_changes: a change made elsewhere shows as drift
    ((outer,), (inner,)) = job["template"], job["template"][0]["template"]
    assert (outer["parallelism"], outer["task_count"]) == (1, 1)
    assert set(outer) == {"parallelism", "task_count", "template"}
    assert set(inner) == {"service_account", "timeout", "max_retries", "containers"}
    assert inner["service_account"] == "${google_service_account.sa[each.value.sa].email}"
    assert (inner["timeout"], inner["max_retries"]) == ("540s", 0)
    assert inner["containers"] == [{
        "image": "${local.forecast_image}",
        "args": "${each.value.args}",
        "env": [{"name": "KESTREL_MODE", "value": "paper"}],
        "resources": [{"limits": {"cpu": "1", "memory": "2Gi"}}],
    }]  # fmt: skip
    assert local("forecast_image").endswith("/forecast@${var.forecast_image_digest}")
    digest = body_var("forecast_image_digest")
    assert digest["default"] == ""
    assert digest["validation"][0]["condition"] == (  # never a tag: a tag could be moved
        '${var.forecast_image_digest == "" || '
        'can(regex("^sha256:[0-9a-f]{64}$", var.forecast_image_digest))}'
    )
    assert local("deployed_forecast_jobs") == (
        '${var.forecast_image_digest == "" ? {} : local.forecast_jobs}'
    )


def _roles() -> set[str]:
    return set(re.findall(r"roles/[A-Za-z0-9.]+", tf_text()))


def test_no_account_can_change_a_job_or_act_as_another() -> None:
    """The exact set of roles granted anywhere. No run.developer, run.admin, editor, owner
    or serviceAccountUser; token creator only for the owner's wall test (pinned in 4E)."""
    assert _roles() == {
        "roles/artifactregistry.writer", "roles/datastore.user", "roles/datastore.viewer",
        "roles/iam.serviceAccountTokenCreator", "roles/logging.logWriter",
        "roles/pubsub.publisher", "roles/pubsub.subscriber", "roles/run.invoker",
        "roles/secretmanager.secretAccessor", "roles/storage.legacyBucketOwner",
        "roles/storage.legacyObjectOwner", "roles/storage.objectCreator",
        "roles/storage.objectUser", "roles/storage.objectViewer",
    }  # fmt: skip


def test_ci_never_deploys() -> None:
    flows = sorted((REPO / ".github" / "workflows").glob("*.y*ml"))
    assert flows
    for p in flows:
        text = p.read_text()
        for bad in ("gcloud", "terraform apply", "terraform plan", "google-github-actions",
                    "id-token", "docker push", "builds submit"):  # fmt: skip
            assert bad not in text, (p.name, bad)
        flow = yaml.safe_load(text)
        assert flow["permissions"] == {"contents": "read"}
        assert not [n for n, j in flow["jobs"].items() if "permissions" in j]


def test_builds_run_only_as_kst_build_and_deploy_nothing() -> None:
    cb = yaml.safe_load((IMAGE / "cloudbuild.yaml").read_text())
    assert cb["serviceAccount"] == (
        "projects/$PROJECT_ID/serviceAccounts/kst-build@$PROJECT_ID.iam.gserviceaccount.com"
    )
    assert set(cb) == {"serviceAccount", "steps", "images", "substitutions", "timeout", "options"}
    assert cb["steps"] == [{
        "name": "gcr.io/cloud-builders/docker",
        "args": ["build", "--file", "infra/image/Dockerfile", "--tag", "${_IMAGE}:${_COMMIT}", "."],
    }]  # fmt: skip
    assert cb["images"] == ["${_IMAGE}:${_COMMIT}"]
    assert cb["options"]["logging"] == "CLOUD_LOGGING_ONLY"
    repo = body("google_artifact_registry_repository", "jobs")
    assert repo["docker_config"] == [{"immutable_tags": True}]
    assert repo["lifecycle"] == [{"prevent_destroy": True}]
    assert body("google_storage_bucket", "build_source")["lifecycle_rule"] == [
        {"condition": [{"age": 30}], "action": [{"type": "Delete"}]}
    ]
    assert f"/{repo['repository_id']}/forecast" in cb["substitutions"]["_IMAGE"]
    # The one place that may name default accounts: the filter of the alert that watches
    # them (F60, pinned whole in test_infra_guard.py). An alert grants nothing.
    tf = tf_text()
    watched = [x for x in tf.splitlines() if "policyDelta.bindingDeltas.member=~" in x]
    assert len(watched) == 1
    assert watched[0].strip().startswith('filter = "log_id(')
    everything = tf.replace(watched[0], "") + (IMAGE / "cloudbuild.yaml").read_text()
    for default in ("compute@developer", "@cloudbuild.gserviceaccount.com", "gcp-sa-cloudbuild"):
        assert default not in everything, default


def test_the_image_is_pinned_and_takes_no_secret_data_or_history() -> None:
    lines = (IMAGE / "Dockerfile").read_text().splitlines()
    froms = [x for x in lines if x.startswith("FROM")]
    assert len(froms) == 2
    assert all(re.search(r"@sha256:[0-9a-f]{64}( AS uv)?$", x) for x in froms)
    copied = {w for x in lines if x.startswith("COPY") and "--from" not in x
              for w in x.split()[1:-1]}  # fmt: skip
    assert copied == {"pyproject.toml", "uv.lock", ".python-version", "packages", "services",
                      "config", "scripts"}  # fmt: skip
    assert "USER 10001:10001" in lines
    assert not [x for x in lines if x.startswith(("ADD", "ARG"))]


def test_schedules_start_paused_and_hold_no_overrides() -> None:
    s = body("google_cloud_scheduler_job", "forecast")
    assert s["paused"] == (
        '${each.key == "digest" ? !var.forecast_digest_live : !var.forecast_schedules_live}'
    )
    for v in ("forecast_digest_live", "forecast_schedules_live"):
        assert body_var(v)["default"] is False
    assert s["time_zone"] == "America/New_York"
    # 0 retries is Google's default. Writing it out shows as a change in every plan; hiding
    # it with ignore_changes would hide retries, a pause or a schedule changed by hand.
    assert set(s) == {"for_each", "name", "region", "schedule", "time_zone", "paused",
                      "attempt_deadline", "http_target", "lifecycle", "depends_on"}  # fmt: skip
    assert s["schedule"] == "${each.value.schedule}"
    (life,) = s["lifecycle"]
    assert set(life) == {"precondition"}
    (http,) = s["http_target"]
    assert http["uri"].endswith("jobs/${google_cloud_run_v2_job.forecast[each.key].name}:run")
    assert set(http) == {"http_method", "uri", "oauth_token"}  # no body: no overrides
    assert http["oauth_token"][0]["service_account_email"] == (
        '${google_service_account.sa["scheduler"].email}'
    )


def test_nothing_goes_live_without_an_alert_recipient() -> None:
    (life,) = body("google_cloud_scheduler_job", "forecast")["lifecycle"]
    assert life["precondition"][0]["condition"] == (
        '${nonsensitive(var.alert_email != "") || '
        "!(var.forecast_schedules_live || var.forecast_digest_live)}"
    )


def test_forward_bucket_policy_is_exactly_readers_and_prefixed_creators() -> None:
    assert local("forward_readers") == ["svc-ingest", "governance", "forecaster", "svc-alerts"]
    assert local("forward_creators") == {"snapshots": "svc-ingest", "state": "governance",
                                         "scoreboard": "governance",
                                         "digest_sent": "svc-alerts"}  # fmt: skip
    pol = data_body("google_iam_policy", "forward")
    readers = "${[for sa in local.forward_readers : local.sa_member[sa]]}"
    owner = ["projectOwner:${var.project_id}"]
    assert pol["binding"] == [
        {"role": "roles/storage.legacyBucketOwner", "members": owner},
        {"role": "roles/storage.legacyObjectOwner", "members": owner},
        {"role": "roles/storage.objectViewer", "members": readers},
    ]
    assert pol["dynamic"] == [{"binding": {
        "for_each": "${local.forward_creators}",
        "content": [{
            "role": "roles/storage.objectCreator",
            "members": ["${local.sa_member[binding.value]}"],
            "condition": [{
                "title": "only-${binding.key}-prefix",
                "description": "Create only under ${binding.key}/ in the forward bucket",
                "expression": 'resource.name.startsWith(\\"projects/_/buckets/'
                '${var.project_id}-kestrel-forward/objects/${binding.key}/\\")',
            }],
        }],
    }}]  # fmt: skip


def test_new_accounts_hold_only_what_their_job_needs() -> None:
    new = {"forecaster", "scheduler", "build"}
    assert new <= set(local("service_accounts"))
    assert not new & set(local("secrets").values())
    assert not new & {v["sa"] for v in local("audit_bucket_access").values()}
    sealed = local("sealed_bucket_grants").values()
    assert not new & {sa for g in sealed for sas in g.values() for sa in sas}
    assert new & {v["sa"] for v in local("firestore_access").values()} == {"forecaster"}


def test_names_match_the_job_config() -> None:
    cfg = json.loads((REPO / "config" / "forecast_cloud.json").read_text())
    p = cfg["project"]
    name = body("google_storage_bucket", "forward")["name"]
    assert name.replace("${var.project_id}", p) == cfg["forward_bucket"]
    assert body("google_pubsub_topic", "forecasts")["name"] == cfg["forecast_topic"]
    sub = body("google_pubsub_subscription", "forecasts_governance")
    assert sub["name"] == cfg["forecast_subscription"]
    for key, job in (("ingest_sa", "ingest"), ("forecaster_sa", "forecast"),
                     ("alerts_sa", "digest")):  # fmt: skip
        want = f"kst-{local('forecast_jobs')[job]['sa']}@{p}.iam.gserviceaccount.com"
        assert cfg[key] == want


def test_forecast_queue_dead_letters_and_alerts() -> None:
    sub = body("google_pubsub_subscription", "forecasts_governance")
    assert sub["topic"] == "${google_pubsub_topic.forecasts.id}"
    assert sub["dead_letter_policy"][0]["dead_letter_topic"] == (
        "${google_pubsub_topic.forecasts_dead.id}"
    )
    wanted: dict[str, tuple[str, ...]] = {
        "forecast_log": ("jsonPayload.kestrel_alert:*", "kestrel-forecast-"),
        "forecast_failed": ("completed_execution_count", "failed"),
        "forecast_dead_letter": ("forecasts_dead_hold.name", "num_undelivered_messages"),
        "forecast_govern_silent": ("condition_absent", "79200s", "COMPARISON_LT",
                                   "kestrel-forecast-govern"),
    }  # fmt: skip
    for name, needles in wanted.items():
        b: dict[str, Any] = body("google_monitoring_alert_policy", name)
        assert all(n in str(b["conditions"]) for n in needles), name
        for c in b["conditions"]:
            (threshold,) = c.get("condition_threshold", [None])
            if threshold is not None and name != "forecast_govern_silent":
                assert (threshold["comparison"], threshold["threshold_value"]) == (
                    "COMPARISON_GT", 0)  # fmt: skip
        assert ("enabled" in b) == (name == "forecast_govern_silent"), name
        assert b["notification_channels"] == (
            "${google_monitoring_notification_channel.owner_email[*].name}"
        )
    silent = body("google_monitoring_alert_policy", "forecast_govern_silent")
    assert silent["enabled"] == "${var.forecast_schedules_live}"


def test_no_budget_is_managed_here() -> None:
    """Budgets already exist on the billing account (owner, 2026-12-22)."""
    assert not [t for t, _ in resources() if "billing" in t]
