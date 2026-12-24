# Phase 4E: separation of duties by IAM (rule 12). Plan only; the owner runs apply.
#
#   governance-ledger bucket: trial registry, gate ledger, submission markers.
#       Create-only objects (objectCreator: no overwrite, no delete) written ONLY
#       by kst-governance. Retention 365 days, NOT locked (lock decision before
#       Phase 11). Head checkpoints are create-only objects under heads/
#       in this bucket too (F03; audit-head keeps only the older ones), and every
#       append is mirrored to the audit log.
#   holdout bucket: the sealed holdout Parquet (on/after holdout_start). Read ONLY
#       by kst-promotion. No service account can write it; the owner uploads once.
#   research lake: research identities get objectViewer, and only after the owner
#       has removed every holdout object and noncurrent version from it
#       (var.grant_research_lake_read, default false; RUNBOOK order).
#   submissions topic: the ONE thing research can write. Research SAs publish;
#       kst-governance pulls from its subscription and decides (drain job).
#   impersonation: NO standing TokenCreator for the owner on any SA (owner, 4E).
#       kst-governance and kst-promotion are granted just in time with gcloud
#       around each run and revoked right after (RUNBOOK). Research SAs and the
#       orchestrator only while var.wall_test is true; then set it back to false.
#   dead letters: a submission that is still not decidable after
#       max_delivery_attempts goes to a dead-letter topic held for 31 days, and an
#       alert fires. A second alert fires when the drain falls a day behind.
#   data access logs: DATA_READ/DATA_WRITE audit logs for Cloud Storage (project
#       wide: audit configs cannot target one bucket), so every holdout and
#       ledger object read is logged with the caller.

locals {
  governance_retention_seconds   = 365 * 24 * 60 * 60 # 365 days, NOT locked (before Phase 11)
  governance_soft_delete_seconds = 30 * 24 * 60 * 60  # 30 days

  # Sealed buckets: AUTHORITATIVE IAM policies (owner, 4E). Only these grants
  # plus projectOwner on the legacy owner roles; Google's projectViewer and
  # projectEditor convenience bindings are removed.
  sealed_bucket_grants = {
    ledger = {
      "roles/storage.objectCreator" = ["governance"]
      "roles/storage.objectViewer"  = ["governance"]
    }
    holdout = {
      "roles/storage.objectViewer" = ["promotion"]
    }
    # Nobody but the owner can write here: checkpoints moved to the ledger bucket (F03).
    head = {
      "roles/storage.objectViewer" = ["orchestrator"]
    }
  }

  research_identities = toset(["team-research", "svc-research"])

  submissions_max_delivery_attempts = 20
  pubsub_service_agent              = "serviceAccount:service-${data.google_project.this.number}@gcp-sa-pubsub.iam.gserviceaccount.com"

  research_lake_readers = var.grant_research_lake_read ? local.research_identities : toset([])

  # orchestrator: the open Phase 3C check (Firestore IAM Condition proven by a
  # real request) runs in the same impersonation test.
  impersonation_targets = (var.owner_member == "" || !var.wall_test) ? toset([]) : setunion(
    toset(["orchestrator"]), local.research_identities
  )
}

resource "google_storage_bucket" "governance_ledger" {
  name     = "${var.project_id}-kestrel-governance-ledger"
  location = upper(var.region)

  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  # Entries are create-only; there is nothing to version.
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

resource "google_storage_bucket" "holdout" {
  name     = "${var.project_id}-kestrel-holdout"
  location = upper(var.region)

  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  # Written once by the owner; the retention policy blocks overwrite and delete.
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

locals {
  sealed_buckets = {
    ledger  = google_storage_bucket.governance_ledger.name
    holdout = google_storage_bucket.holdout.name
    head    = google_storage_bucket.audit_head.name
  }
}

# IAM member strings built from names, NOT from google_service_account.sa: a policy
# that refers to that resource is only computed at apply whenever ANY account is
# added, and the plan then shows every sealed policy as "(known after apply)".
# An unknown key still fails the plan.
locals {
  sa_member = {
    for k in keys(local.service_accounts) :
    k => "serviceAccount:${var.name_prefix}-${k}@${var.project_id}.iam.gserviceaccount.com"
  }
}

data "google_iam_policy" "sealed" {
  for_each = local.sealed_bucket_grants

  binding {
    role    = "roles/storage.legacyBucketOwner"
    members = ["projectOwner:${var.project_id}"]
  }
  binding {
    role    = "roles/storage.legacyObjectOwner"
    members = ["projectOwner:${var.project_id}"]
  }

  dynamic "binding" {
    for_each = each.value
    content {
      role    = binding.key
      members = [for sa in binding.value : local.sa_member[sa]]
    }
  }
}

resource "google_storage_bucket_iam_policy" "sealed" {
  for_each = local.sealed_bucket_grants

  bucket      = local.sealed_buckets[each.key]
  policy_data = data.google_iam_policy.sealed[each.key].policy_data

  # On the resource, never on the data source (that would defer the policy again).
  depends_on = [google_service_account.sa]
}

# Migration (4E): the per-member grants on the sealed buckets are now part of the
# authoritative policies. Forget them WITHOUT destroying (a destroy would revoke a
# binding the policy just set). Audit-log grants keep their state under a new name.
removed {
  from = google_storage_bucket_iam_member.governance
  lifecycle {
    destroy = false
  }
}

moved {
  from = google_storage_bucket_iam_member.audit["orchestrator-creator"]
  to   = google_storage_bucket_iam_member.audit_log["orchestrator-creator"]
}
moved {
  from = google_storage_bucket_iam_member.audit["orchestrator-viewer"]
  to   = google_storage_bucket_iam_member.audit_log["orchestrator-viewer"]
}
moved {
  from = google_storage_bucket_iam_member.audit["governance-viewer"]
  to   = google_storage_bucket_iam_member.audit_log["governance-viewer"]
}
moved {
  from = google_storage_bucket_iam_member.audit["governance-creator"]
  to   = google_storage_bucket_iam_member.audit_log["governance-creator"]
}

removed {
  from = google_storage_bucket_iam_member.audit # the two audit-head instances left
  lifecycle {
    destroy = false
  }
}

resource "google_storage_bucket_iam_member" "research_lake_reader" {
  for_each = local.research_lake_readers

  bucket = google_storage_bucket.research_lake.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.sa[each.value].email}"
}

resource "google_pubsub_topic" "submissions" {
  name                       = "kestrel-trial-submissions"
  message_retention_duration = "604800s" # 7 days

  labels = {
    app = "kestrel"
  }

  depends_on = [google_project_service.apis]
}

# Pull only (no push endpoint). Undecided messages are redelivered.
resource "google_pubsub_subscription" "submissions_governance" {
  name                       = "kestrel-trial-submissions-governance"
  topic                      = google_pubsub_topic.submissions.id
  ack_deadline_seconds       = 60
  message_retention_duration = "604800s"
  retain_acked_messages      = false

  expiration_policy {
    ttl = "" # never expires
  }

  # A nacked (not-yet-decidable) message comes back after a back-off...
  retry_policy {
    minimum_backoff = "60s"
    maximum_backoff = "600s"
  }

  # ...and after max attempts it is dead-lettered (held, alerted), never dropped.
  dead_letter_policy {
    dead_letter_topic     = google_pubsub_topic.submissions_dead.id
    max_delivery_attempts = local.submissions_max_delivery_attempts
  }

  labels = {
    app = "kestrel"
  }
}

data "google_project" "this" {
  project_id = var.project_id
}

resource "google_pubsub_topic" "submissions_dead" {
  name                       = "kestrel-trial-submissions-dead"
  message_retention_duration = "2678400s" # 31 days

  labels = {
    app = "kestrel"
  }

  depends_on = [google_project_service.apis]
}

# Holds dead letters for inspection (a topic alone keeps nothing to pull).
resource "google_pubsub_subscription" "submissions_dead_hold" {
  name                       = "kestrel-trial-submissions-dead-hold"
  topic                      = google_pubsub_topic.submissions_dead.id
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

# The Pub/Sub service agent forwards dead letters: publish on the dead topic,
# acknowledge on the source subscription. Nothing else.
resource "google_pubsub_topic_iam_member" "dead_letter_forward" {
  topic  = google_pubsub_topic.submissions_dead.name
  role   = "roles/pubsub.publisher"
  member = local.pubsub_service_agent
}

resource "google_pubsub_subscription_iam_member" "dead_letter_ack" {
  subscription = google_pubsub_subscription.submissions_governance.name
  role         = "roles/pubsub.subscriber"
  member       = local.pubsub_service_agent
}

# The owner's email (var.alert_email, set only in the gitignored terraform.tfvars).
resource "google_monitoring_notification_channel" "owner_email" {
  count = nonsensitive(var.alert_email == "") ? 0 : 1 # emptiness only; the address stays sensitive

  display_name = "Kestrel owner email"
  type         = "email"
  labels = {
    email_address = var.alert_email
  }

  depends_on = [google_project_service.apis]
}

resource "google_monitoring_alert_policy" "submissions_dead_letter" {
  display_name = "Kestrel: research submission dead-lettered"
  combiner     = "OR"

  conditions {
    display_name = "dead-letter hold has messages"
    condition_threshold {
      filter          = "resource.type = \"pubsub_subscription\" AND resource.labels.subscription_id = \"${google_pubsub_subscription.submissions_dead_hold.name}\" AND metric.type = \"pubsub.googleapis.com/subscription/num_undelivered_messages\""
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

resource "google_monitoring_alert_policy" "submissions_drain_behind" {
  display_name = "Kestrel: governance drain a day behind"
  combiner     = "OR"

  conditions {
    display_name = "oldest unacked submission older than 1 day"
    condition_threshold {
      filter          = "resource.type = \"pubsub_subscription\" AND resource.labels.subscription_id = \"${google_pubsub_subscription.submissions_governance.name}\" AND metric.type = \"pubsub.googleapis.com/subscription/oldest_unacked_message_age\""
      comparison      = "COMPARISON_GT"
      threshold_value = 86400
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

# A default account (Compute, Cloud Build, App Engine) was given a project role (F60).
# Google grants these itself when a service is enabled, as on 2026-12-23: Editor could
# have changed the govern job. Those grants are in the Admin Activity log, always on.
# "ADD" and the account may come from two changes of one request: at worst one email too many.
resource "google_monitoring_alert_policy" "default_account_role" {
  display_name = "Kestrel: default account given a project role"
  combiner     = "OR"

  conditions {
    display_name = "project role added to a default account"
    condition_matched_log {
      filter = "log_id(\"cloudaudit.googleapis.com/activity\") AND resource.type=\"project\" AND protoPayload.methodName=~\"SetIamPolicy$\" AND protoPayload.serviceData.policyDelta.bindingDeltas.action=\"ADD\" AND protoPayload.serviceData.policyDelta.bindingDeltas.member=~\"-compute@developer[.]gserviceaccount[.]com$|@cloudbuild[.]gserviceaccount[.]com$|@appspot[.]gserviceaccount[.]com$\""
    }
  }

  alert_strategy {
    notification_rate_limit {
      period = "300s"
    }
    auto_close = "86400s"
  }

  documentation {
    mime_type = "text/markdown"
    content   = "A default account was given a project role. Kestrel uses none of them. Run the default-accounts check in docs/RUNBOOK.md and remove the role."
  }

  notification_channels = google_monitoring_notification_channel.owner_email[*].name
  depends_on            = [google_project_service.apis]
}

# Data-access audit logs for Cloud Storage (owner, 4E). Project wide by necessity.
resource "google_project_iam_audit_config" "storage_data_access" {
  project = var.project_id
  service = "storage.googleapis.com"

  audit_log_config {
    log_type = "DATA_READ"
  }
  audit_log_config {
    log_type = "DATA_WRITE"
  }
}

resource "google_pubsub_topic_iam_member" "submit" {
  for_each = local.research_identities

  topic  = google_pubsub_topic.submissions.name
  role   = "roles/pubsub.publisher"
  member = "serviceAccount:${google_service_account.sa[each.value].email}"
}

resource "google_pubsub_subscription_iam_member" "drain" {
  subscription = google_pubsub_subscription.submissions_governance.name
  role         = "roles/pubsub.subscriber"
  member       = "serviceAccount:${google_service_account.sa["governance"].email}"
}

resource "google_service_account_iam_member" "owner_impersonation" {
  for_each = local.impersonation_targets

  service_account_id = google_service_account.sa[each.value].name
  role               = "roles/iam.serviceAccountTokenCreator"
  member             = var.owner_member
}
