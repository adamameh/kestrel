provider "google" {
  project = var.project_id
  region  = var.region
}

locals {
  apis = toset([
    "cloudresourcemanager.googleapis.com",
    "iam.googleapis.com",
    "run.googleapis.com",
    "cloudscheduler.googleapis.com",
    "pubsub.googleapis.com",
    "bigquery.googleapis.com",
    "firestore.googleapis.com",
    "storage.googleapis.com",
    "secretmanager.googleapis.com",
    "monitoring.googleapis.com",
    "logging.googleapis.com",
  ])

  # One least-privilege identity per service and per agent team (CLAUDE.md).
  # NO IAM bindings in Phase 0: each binding is added with the phase that needs it.
  service_accounts = {
    "svc-ingest"         = "Ingest service"
    "svc-executor"       = "Deterministic executor (paper). Only identity that will read broker keys."
    "svc-research"       = "Research service"
    "svc-backtester"     = "Backtester / validation harness"
    "svc-ops"            = "Ops watchdog"
    "svc-command-center" = "Command Center UI. Must never hold trading keys."
    "orchestrator"       = "Agent orchestrator"
    "team-research"      = "Research Team agents"
    "team-web"           = "Web/Dashboard Team agents"
    "team-trading"       = "Trading Team monitoring agents (never place orders)"
    "team-opportunities" = "Opportunities Team agents (scout mode only)"
    "governance"         = "Owns validation harness, trial registry, holdout, audit log, budgets (separation of duties)"
  }

  # Secret Manager entries: NAMES ONLY. No versions/values are created here.
  # Values are added by hand: `gcloud secrets versions add <name> --data-file=-`.
  secrets = toset([
    "alpaca-paper-key-id",
    "alpaca-paper-secret-key",
  ])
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

  secret_id = each.value
  labels = {
    app  = "kestrel"
    mode = "paper"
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

  labels = {
    app = "kestrel"
  }

  depends_on = [google_project_service.apis]
}

resource "google_bigquery_dataset" "market" {
  dataset_id                 = "kestrel_market"
  location                   = var.region
  description                = "Kestrel live market bars (ingest). Tables are added in Phase 3."
  delete_contents_on_destroy = false

  labels = {
    app = "kestrel"
  }

  depends_on = [google_project_service.apis]
}

resource "google_pubsub_topic" "bars_raw" {
  name                       = "bars-raw"
  message_retention_duration = "86400s"

  labels = {
    app = "kestrel"
  }

  depends_on = [google_project_service.apis]
}
