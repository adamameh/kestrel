output "service_account_emails" {
  description = "Service account emails by short name."
  value       = { for k, sa in google_service_account.sa : k => sa.email }
}

output "secret_ids" {
  description = "Secret Manager secret IDs (names only)."
  value       = sort([for s in google_secret_manager_secret.secret : s.secret_id])
}

output "research_lake_bucket" {
  value = google_storage_bucket.research_lake.name
}

output "secret_readers" {
  description = "Secret name -> the single service account that may read it."
  value       = { for k, m in google_secret_manager_secret_iam_member.reader : k => m.member }
}

output "firestore_databases" {
  value = { for k, d in google_firestore_database.safety : k => d.name }
}

output "audit_log_bucket" {
  value = google_storage_bucket.audit_log.name
}

output "audit_head_bucket" {
  value = google_storage_bucket.audit_head.name
}

output "governance_ledger_bucket" {
  value = google_storage_bucket.governance_ledger.name
}

output "holdout_bucket" {
  value = google_storage_bucket.holdout.name
}

output "submissions_topic" {
  value = google_pubsub_topic.submissions.name
}

output "forecast_jobs" {
  description = "Cloud Run job -> service account and image."
  value = { for k, j in google_cloud_run_v2_job.forecast : j.name => {
    service_account = j.template[0].template[0].service_account
    image           = j.template[0].template[0].containers[0].image
  } }
}
