# Phase 3C: storage for the safety core (kill switches, budgets, approvals, audit).
# Plan only; the owner runs apply.
#
# Firestore has no per-database IAM resource, so database access is a
# project-level member CONDITIONED on the database resource name (IAM Conditions).
# Two databases so IAM can separate writers:
#   control: kill switches + approval decisions. Written only by the owner (no SA
#            has write). Services read.
#   runtime: budgets + approval requests/consumption. Orchestrator writes.
# Firestore IAM cannot restrict by collection or field value, so svc-ops gets
# read-only on control (it cannot be limited to "halted=true only").

locals {
  firestore_dbs = {
    control = "kestrel-control"
    runtime = "kestrel-runtime"
  }

  firestore_access = {
    "orchestrator-runtime-user"   = { sa = "orchestrator", role = "roles/datastore.user", db = "runtime" }
    "orchestrator-control-viewer" = { sa = "orchestrator", role = "roles/datastore.viewer", db = "control" }
    "ops-control-viewer"          = { sa = "svc-ops", role = "roles/datastore.viewer", db = "control" }
    # Phase 5A.2b: the forecast jobs read the kill switches; nobody writes them.
    "governance-control-viewer" = { sa = "governance", role = "roles/datastore.viewer", db = "control" }
    "forecaster-control-viewer" = { sa = "forecaster", role = "roles/datastore.viewer", db = "control" }
    "ingest-control-viewer"     = { sa = "svc-ingest", role = "roles/datastore.viewer", db = "control" }
    "alerts-control-viewer"     = { sa = "svc-alerts", role = "roles/datastore.viewer", db = "control" }
  }

  audit_retention_seconds   = 90 * 24 * 60 * 60 # 90 days, NOT locked (lock decision before Phase 11)
  audit_soft_delete_seconds = 30 * 24 * 60 * 60 # 30 days

  # Bucket-level grants. objectCreator cannot delete or overwrite; together with
  # if_generation_match=0 an entry can only ever be created once.
  audit_bucket_access = {
    # prefix: creators are confined by an IAM Condition to their own chain (4E):
    # the orchestrator writes entries/, governance writes governance/.
    "orchestrator-creator" = { bucket = "log", sa = "orchestrator", role = "roles/storage.objectCreator", prefix = "entries/" }
    "orchestrator-viewer"  = { bucket = "log", sa = "orchestrator", role = "roles/storage.objectViewer", prefix = "" }
    "governance-viewer"    = { bucket = "log", sa = "governance", role = "roles/storage.objectViewer", prefix = "" }
    "governance-creator"   = { bucket = "log", sa = "governance", role = "roles/storage.objectCreator", prefix = "governance/" }
    # audit-head grants live in the authoritative bucket policy (governance.tf, sealed).
  }
}

resource "google_firestore_database" "safety" {
  for_each = local.firestore_dbs

  name                    = each.value
  location_id             = var.region
  type                    = "FIRESTORE_NATIVE"
  delete_protection_state = "DELETE_PROTECTION_ENABLED"
  deletion_policy         = "ABANDON"

  depends_on = [google_project_service.apis]
}

resource "google_project_iam_member" "firestore_db" {
  for_each = local.firestore_access

  project = var.project_id
  role    = each.value.role
  member  = "serviceAccount:${google_service_account.sa[each.value.sa].email}"

  condition {
    title       = "only-${each.value.db}-db"
    description = "Firestore access limited to the ${local.firestore_dbs[each.value.db]} database"
    expression  = "resource.name == \"projects/${var.project_id}/databases/${local.firestore_dbs[each.value.db]}\""
  }

  depends_on = [google_firestore_database.safety]
}

resource "google_storage_bucket" "audit_log" {
  name     = "${var.project_id}-kestrel-audit-log"
  location = upper(var.region)

  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  # Entries are create-only; there is nothing to version.
  versioning {
    enabled = false
  }

  retention_policy {
    retention_period = local.audit_retention_seconds
    is_locked        = false
  }

  # Deleted objects stay recoverable for 30 days (default is 7).
  soft_delete_policy {
    retention_duration_seconds = local.audit_soft_delete_seconds
  }

  lifecycle {
    prevent_destroy = true
  }

  labels = {
    app = "kestrel"
  }

  depends_on = [google_project_service.apis]
}

resource "google_storage_bucket" "audit_head" {
  name     = "${var.project_id}-kestrel-audit-head"
  location = upper(var.region)

  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  # Checkpoints from before F03 (overwritten in place), kept as history. New ones are
  # create-only objects under heads/ in the governance-ledger bucket.
  versioning {
    enabled = true
  }

  lifecycle {
    prevent_destroy = true
  }

  labels = {
    app = "kestrel"
  }

  depends_on = [google_project_service.apis]
}

resource "google_storage_bucket_iam_member" "audit_log" {
  for_each = local.audit_bucket_access

  bucket = google_storage_bucket.audit_log.name
  role   = each.value.role
  member = "serviceAccount:${google_service_account.sa[each.value.sa].email}"

  dynamic "condition" {
    for_each = each.value.prefix == "" ? [] : [each.value.prefix]
    content {
      title       = "only-${trimsuffix(condition.value, "/")}-prefix"
      description = "Create only under ${condition.value} in the audit log"
      expression  = "resource.name.startsWith(\"projects/_/buckets/${google_storage_bucket.audit_log.name}/objects/${condition.value}\")"
    }
  }
}
