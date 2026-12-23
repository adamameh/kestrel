# Phase 5A.2b: the official forecast jobs on Cloud Run. Plan only; the owner runs apply.
#
#   ingest    kst-svc-ingest   Alpaca data -> immutable snapshot in the forward bucket
#   govern    kst-governance   settle, drain the forecast queue into the ledger, score
#   forecast  kst-forecaster   read the snapshot, publish forecasts to one topic
#   digest    kst-svc-alerts   post the scoreboard to Slack
#
# Whoever controls the govern job controls the ledger. Its image and environment are set
# only here, by the owner's apply: CI never deploys, no account holds run.developer or
# run.admin, and the scheduler's role cannot override arguments or environment.
# Two applies: with forecast_image_digest empty there are no jobs, only the registry and
# build account; after the build, set the digest. Schedules start paused.

locals {
  forecast_jobs = {
    ingest = {
      sa       = "svc-ingest"
      args     = ["scripts.forecast_cloud", "ingest"]
      schedule = "*/10 13-17 * * 1-5"
    }
    # Two minutes before the lock (close + 60) as well, so data sealed 50 minutes after
    # the close still makes it. Every day of the week, so the "no govern run" alert has no weekend gap.
    govern = {
      sa       = "governance"
      args     = ["scripts.governance_job", "forecast-govern"]
      schedule = "3,13,23,33,43,53,58 13-17 * * *"
    }
    forecast = {
      sa       = "forecaster"
      args     = ["scripts.forecast_cloud", "forecast"]
      schedule = "6-59/10 13-17 * * 1-5"
    }
    digest = {
      sa       = "svc-alerts"
      args     = ["scripts.forecast_cloud", "digest"]
      schedule = "9-59/10 13-17 * * 1-5"
    }
  }

  forecast_image         = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.jobs.repository_id}/forecast@${var.forecast_image_digest}"
  deployed_forecast_jobs = var.forecast_image_digest == "" ? {} : local.forecast_jobs

  # Bucket-wide read (without list permission a missing object reads as 403, not 404);
  # create-only writes, each account under its own prefixes.
  forward_readers = ["svc-ingest", "governance", "forecaster", "svc-alerts"]
  forward_creators = {
    snapshots   = "svc-ingest"
    state       = "governance"
    scoreboard  = "governance"
    digest_sent = "svc-alerts"
  }
}

# ------------------------------------------------------------------ forward bucket
resource "google_storage_bucket" "forward" {
  name     = "${var.project_id}-kestrel-forward"
  location = upper(var.region)

  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  # Objects are create-only; there is nothing to version.
  versioning {
    enabled = false
  }

  retention_policy {
    retention_period = local.governance_retention_seconds
    is_locked        = false
  }

  soft_delete_policy {
    retention_duration_seconds = local.governance_soft_delete_seconds
  }

  lifecycle {
    prevent_destroy = true
  }

  labels = {
    app = "kestrel"
  }

  depends_on = [google_project_service.apis]
}

data "google_iam_policy" "forward" {
  binding {
    role    = "roles/storage.legacyBucketOwner"
    members = ["projectOwner:${var.project_id}"]
  }
  binding {
    role    = "roles/storage.legacyObjectOwner"
    members = ["projectOwner:${var.project_id}"]
  }
  binding {
    role    = "roles/storage.objectViewer"
    members = [for sa in local.forward_readers : local.sa_member[sa]]
  }

  dynamic "binding" {
    for_each = local.forward_creators
    content {
      role    = "roles/storage.objectCreator"
      members = [local.sa_member[binding.value]]
      condition {
        title       = "only-${binding.key}-prefix"
        description = "Create only under ${binding.key}/ in the forward bucket"
        expression  = "resource.name.startsWith(\"projects/_/buckets/${var.project_id}-kestrel-forward/objects/${binding.key}/\")"
      }
    }
  }
}

# Authoritative, like the sealed buckets: only the grants above exist.
resource "google_storage_bucket_iam_policy" "forward" {
  bucket      = google_storage_bucket.forward.name
  policy_data = data.google_iam_policy.forward.policy_data

  depends_on = [google_service_account.sa]
}

# ------------------------------------------------------------------ forecast queue
resource "google_pubsub_topic" "forecasts" {
  name                       = "kestrel-forecasts"
  message_retention_duration = "604800s" # 7 days

  labels = {
    app = "kestrel"
  }

  depends_on = [google_project_service.apis]
}

resource "google_pubsub_subscription" "forecasts_governance" {
  name                       = "kestrel-forecasts-governance"
  topic                      = google_pubsub_topic.forecasts.id
  ack_deadline_seconds       = 300 # the ledger is verified in full before each decision
  message_retention_duration = "604800s"
  retain_acked_messages      = false

  expiration_policy {
    ttl = "" # never expires
  }

  # Short back-off: a forecast must be decided within 60 minutes of the close.
  retry_policy {
    minimum_backoff = "10s"
    maximum_backoff = "300s"
  }

  dead_letter_policy {
    dead_letter_topic     = google_pubsub_topic.forecasts_dead.id
    max_delivery_attempts = local.submissions_max_delivery_attempts
  }

  labels = {
    app = "kestrel"
  }
}

resource "google_pubsub_topic" "forecasts_dead" {
  name                       = "kestrel-forecasts-dead"
  message_retention_duration = "2678400s" # 31 days

  labels = {
    app = "kestrel"
  }

  depends_on = [google_project_service.apis]
}

resource "google_pubsub_subscription" "forecasts_dead_hold" {
  name                       = "kestrel-forecasts-dead-hold"
  topic                      = google_pubsub_topic.forecasts_dead.id
  ack_deadline_seconds       = 60
  message_retention_duration = "604800s"
  retain_acked_messages      = false

  expiration_policy {
    ttl = ""
  }

  labels = {
    app = "kestrel"
  }
}

resource "google_pubsub_topic_iam_member" "forecast_publish" {
  topic  = google_pubsub_topic.forecasts.name
  role   = "roles/pubsub.publisher"
  member = "serviceAccount:${google_service_account.sa["forecaster"].email}"
}

resource "google_pubsub_subscription_iam_member" "forecast_drain" {
  subscription = google_pubsub_subscription.forecasts_governance.name
  role         = "roles/pubsub.subscriber"
  member       = "serviceAccount:${google_service_account.sa["governance"].email}"
}

resource "google_pubsub_topic_iam_member" "forecast_dead_letter_forward" {
  topic  = google_pubsub_topic.forecasts_dead.name
  role   = "roles/pubsub.publisher"
  member = local.pubsub_service_agent
}

resource "google_pubsub_subscription_iam_member" "forecast_dead_letter_ack" {
  subscription = google_pubsub_subscription.forecasts_governance.name
  role         = "roles/pubsub.subscriber"
  member       = local.pubsub_service_agent
}

# ------------------------------------------------------------------ image and build
resource "google_artifact_registry_repository" "jobs" {
  repository_id = "kestrel-jobs"
  location      = var.region
  format        = "DOCKER"
  description   = "Images of the Kestrel Cloud Run jobs. Pushed only by kst-build."

  docker_config {
    immutable_tags = true
  }

  lifecycle {
    prevent_destroy = true # the jobs run from it
  }

  labels = {
    app = "kestrel"
  }

  depends_on = [google_project_service.apis]
}

# Source archives the owner submits (git archive of one commit). No data, no secrets.
resource "google_storage_bucket" "build_source" {
  name     = "${var.project_id}-kestrel-build-source"
  location = upper(var.region)

  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  lifecycle_rule {
    condition {
      age = 30
    }
    action {
      type = "Delete"
    }
  }

  lifecycle {
    prevent_destroy = true
  }

  labels = {
    app = "kestrel"
  }

  depends_on = [google_project_service.apis]
}

resource "google_storage_bucket_iam_member" "build_source_reader" {
  bucket = google_storage_bucket.build_source.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.sa["build"].email}"
}

resource "google_artifact_registry_repository_iam_member" "build_push" {
  location   = google_artifact_registry_repository.jobs.location
  repository = google_artifact_registry_repository.jobs.name
  role       = "roles/artifactregistry.writer"
  member     = "serviceAccount:${google_service_account.sa["build"].email}"
}

# The one unconditioned project grant: write-only build logs. Cloud Build refuses a
# user-managed account that cannot log, and logWriter has no narrower resource.
resource "google_project_iam_member" "build_logs" {
  project = var.project_id
  role    = "roles/logging.logWriter"
  member  = "serviceAccount:${google_service_account.sa["build"].email}"
}

# ------------------------------------------------------------------ jobs
resource "google_cloud_run_v2_job" "forecast" {
  for_each = local.deployed_forecast_jobs

  name                = "kestrel-forecast-${each.key}"
  location            = var.region
  deletion_protection = true

  template {
    parallelism = 1
    task_count  = 1

    template {
      service_account = google_service_account.sa[each.value.sa].email
      timeout         = "540s" # shorter than the 10-minute schedule
      max_retries     = 0      # the next scheduled run is the retry

      containers {
        image = local.forecast_image
        args  = each.value.args

        env {
          name  = "KESTREL_MODE"
          value = "paper"
        }

        resources {
          limits = {
            cpu    = "1"
            memory = "2Gi"
          }
        }
      }
    }
  }

  labels = {
    app = "kestrel"
  }

  depends_on = [google_project_service.apis]
}

# run.invoker may start a job as configured. It has no run.jobs.runWithOverrides.
resource "google_cloud_run_v2_job_iam_member" "scheduler" {
  for_each = local.deployed_forecast_jobs

  name     = google_cloud_run_v2_job.forecast[each.key].name
  location = var.region
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.sa["scheduler"].email}"
}

# Fires often; each job decides from Alpaca's calendar whether there is work (rule 7).
resource "google_cloud_scheduler_job" "forecast" {
  for_each = local.deployed_forecast_jobs

  name             = "kestrel-forecast-${each.key}"
  region           = var.region
  schedule         = each.value.schedule
  time_zone        = "America/New_York"
  paused           = each.key == "digest" ? !var.forecast_digest_live : !var.forecast_schedules_live
  attempt_deadline = "60s"

  # No retry_config on purpose. Cloud Scheduler's default is 0 retries and Google leaves
  # default values out of its answer, so an explicit 0 shows as a change in every plan.
  # Never ignore_changes instead: retries added by hand must show up as drift.

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.forecast[each.key].name}:run"

    oauth_token {
      service_account_email = google_service_account.sa["scheduler"].email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }

  lifecycle {
    precondition {
      condition     = nonsensitive(var.alert_email != "") || !(var.forecast_schedules_live || var.forecast_digest_live)
      error_message = "Set alert_email before going live: failures would reach nobody."
    }
  }

  depends_on = [google_cloud_run_v2_job_iam_member.scheduler]
}

# ------------------------------------------------------------------ alerts (owner email)
# Every line the jobs log with kestrel_alert: halt, missed session, bad data, drain
# stopped, not initialised, job failed.
resource "google_monitoring_alert_policy" "forecast_log" {
  display_name = "Kestrel: forecast job alert"
  combiner     = "OR"

  conditions {
    display_name = "a forecast job logged kestrel_alert"
    condition_matched_log {
      filter = "resource.type=\"cloud_run_job\" AND resource.labels.job_name=~\"^kestrel-forecast-\" AND jsonPayload.kestrel_alert:*"
      label_extractors = {
        kind = "EXTRACT(jsonPayload.kestrel_alert)"
      }
    }
  }

  alert_strategy {
    notification_rate_limit {
      period = "300s" # short: one problem must not hide the next
    }
    auto_close = "86400s"
  }

  notification_channels = google_monitoring_notification_channel.owner_email[*].name
  depends_on            = [google_project_service.apis]
}

# A crash that logs nothing (out of memory, timeout, bad image).
resource "google_monitoring_alert_policy" "forecast_failed" {
  display_name = "Kestrel: forecast job execution failed"
  combiner     = "OR"

  conditions {
    display_name = "failed executions"
    condition_threshold {
      filter          = "resource.type = \"cloud_run_job\" AND resource.labels.job_name = starts_with(\"kestrel-forecast-\") AND metric.type = \"run.googleapis.com/job/completed_execution_count\" AND metric.labels.result = \"failed\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period   = "600s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }

  notification_channels = google_monitoring_notification_channel.owner_email[*].name
  depends_on            = [google_project_service.apis]
}

resource "google_monitoring_alert_policy" "forecast_dead_letter" {
  display_name = "Kestrel: forecast dead-lettered"
  combiner     = "OR"

  conditions {
    display_name = "dead-letter hold has messages"
    condition_threshold {
      filter          = "resource.type = \"pubsub_subscription\" AND resource.labels.subscription_id = \"${google_pubsub_subscription.forecasts_dead_hold.name}\" AND metric.type = \"pubsub.googleapis.com/subscription/num_undelivered_messages\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "0s"
      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_MAX"
      }
    }
  }

  notification_channels = google_monitoring_notification_channel.owner_email[*].name
  depends_on            = [google_project_service.apis]
}

# Silence is a failure too: nothing else would report a dead scheduler. The longest
# normal gap is 17:58 to 13:03 (19 h 5 min; one hour more when the clocks go back).
# Two conditions, because a quiet counter may report zeros or stop reporting.
resource "google_monitoring_alert_policy" "forecast_govern_silent" {
  display_name = "Kestrel: no governance run for 22 hours"
  combiner     = "OR"
  enabled      = var.forecast_schedules_live

  conditions {
    display_name = "fewer than one completed run in 22 hours"
    condition_threshold {
      filter          = "resource.type = \"cloud_run_job\" AND resource.labels.job_name = \"kestrel-forecast-govern\" AND metric.type = \"run.googleapis.com/job/completed_execution_count\""
      comparison      = "COMPARISON_LT"
      threshold_value = 1
      duration        = "0s"
      aggregations {
        alignment_period     = "79200s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }
  conditions {
    display_name = "no data on completed runs for 22 hours"
    condition_absent {
      filter   = "resource.type = \"cloud_run_job\" AND resource.labels.job_name = \"kestrel-forecast-govern\" AND metric.type = \"run.googleapis.com/job/completed_execution_count\""
      duration = "79200s"
      aggregations {
        alignment_period     = "300s"
        per_series_aligner   = "ALIGN_SUM"
        cross_series_reducer = "REDUCE_SUM"
      }
    }
  }

  notification_channels = google_monitoring_notification_channel.owner_email[*].name
  depends_on            = [google_project_service.apis]
}
