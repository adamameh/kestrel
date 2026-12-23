provider "google" {
  project = var.project_id
  region  = var.region
}

locals {
  apis = toset([
    "cloudresourcemanager.googleapis.com",
    "iam.googleapis.com",
    "firestore.googleapis.com",
    "storage.googleapis.com",
    "secretmanager.googleapis.com",
    "monitoring.googleapis.com",
    "logging.googleapis.com",
    "policytroubleshooter.googleapis.com", # read-only IAM checks (Phase 3C follow-up)
    "pubsub.googleapis.com",               # research -> governance submissions (Phase 4E)
    "run.googleapis.com",                  # forecast jobs (Phase 5A.2b); no services
    "cloudscheduler.googleapis.com",
    "artifactregistry.googleapis.com",
    "cloudbuild.googleapis.com",
  ])

  # One least-privilege identity per service and per agent team (CLAUDE.md).
  # IAM is added only with the phase that needs it. Phase 3A: secret-level
  # secretAccessor members only (see the reader resource). Phase 3C: bucket-level
  # audit grants and Firestore grants conditioned on one database (safety_stores.tf).
  # No unconditioned project-level IAM, except write-only build logs (forecast.tf).
  service_accounts = {
    "svc-ingest"         = "Ingest service"
    "svc-executor"       = "Deterministic executor (paper). Only identity that will read broker keys."
    "svc-research"       = "Research service"
    "svc-backtester"     = "Backtester / validation harness"
    "svc-ops"            = "Ops watchdog"
    "svc-command-center" = "Command Center UI. Must never hold trading keys."
    "svc-alerts"         = "Alert delivery (Slack). Reads only the alerts webhook secret; no trading keys."
    "orchestrator"       = "Agent orchestrator"
    "team-research"      = "Research Team agents"
    "team-web"           = "Web/Dashboard Team agents"
    "team-trading"       = "Trading Team monitoring agents (never place orders)"
    "team-opportunities" = "Opportunities Team agents (scout mode only)"
    "governance"         = "Owns validation harness, trial registry, holdout, audit log, budgets (separation of duties)"
    "promotion"          = "Promotion job: the ONLY reader of the sealed holdout bucket (Phase 4E). No other grant."
    "forecaster"         = "Forecast job: publishes to the forecast topic only. Cannot write the ledger."
    "scheduler"          = "Cloud Scheduler: starts the forecast jobs as configured, nothing else."
    "build"              = "Cloud Build: pushes job images. Deploys nothing."
  }

  # Secret Manager entries: NAMES ONLY. No versions/values are created here.
  # Values are added by hand with a hidden prompt (see docs/RUNBOOK.md).
  # Each secret maps to the ONE service account allowed to read it.
  #   alpaca-paper-*: paper TRADING keys -> executor only (sole order placer).
  #   alpaca-data-*:  separate paper account used for market data only -> ingest.
  #   kestrel-slack-alerts-webhook: owner's Slack channel webhook -> svc-alerts only.
  secrets = {
    "alpaca-paper-key-id"          = "svc-executor"
    "alpaca-paper-secret-key"      = "svc-executor"
    "alpaca-data-key-id"           = "svc-ingest"
    "alpaca-data-secret-key"       = "svc-ingest"
    "kestrel-slack-alerts-webhook" = "svc-alerts"
  }
}

resource "google_project_service" "apis" {
  for_each = local.apis

  service            = each.value
  disable_on_destroy = false
}

resource "google_service_account" "sa" {
  for_each = local.service_accounts

  account_id   = "${var.name_prefix}-${each.key}"
  display_name = "Kestrel ${each.key}"
  description  = each.value

  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret" "secret" {
  for_each = local.secrets

  secret_id           = each.key
  deletion_protection = true
  labels = {
    app    = "kestrel"
    mode   = "paper"
    reader = each.value
  }

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }

  depends_on = [google_project_service.apis]
}

# Secret-level (never project-level) read access: one reader per secret.
resource "google_secret_manager_secret_iam_member" "reader" {
  for_each = local.secrets

  secret_id = google_secret_manager_secret.secret[each.key].secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.sa[each.value].email}"
}

resource "google_firestore_database" "default" {
  name                    = "(default)"
  location_id             = var.region
  type                    = "FIRESTORE_NATIVE"
  delete_protection_state = "DELETE_PROTECTION_ENABLED"
  deletion_policy         = "ABANDON"

  depends_on = [google_project_service.apis]
}

resource "google_storage_bucket" "research_lake" {
  name     = "${var.project_id}-kestrel-research-lake"
  location = upper(var.region)

  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  versioning {
    enabled = true
  }

  # Bound storage cost: a replaced or deleted object's old version is kept for
  # 30 days (recovery window), then removed. Live objects are never touched.
  lifecycle_rule {
    condition {
      days_since_noncurrent_time = 30
      with_state                 = "ARCHIVED"
    }
    action {
      type = "Delete"
    }
  }

  labels = {
    app = "kestrel"
  }

  lifecycle {
    prevent_destroy = true
  }

  depends_on = [google_project_service.apis]
}
