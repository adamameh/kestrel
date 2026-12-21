output "service_account_emails" {
  description = "Service account emails by short name."
  value       = { for k, sa in google_service_account.sa : k => sa.email }
}

output "secret_ids" {
  description = "Secret Manager secret IDs (names only)."
  value       = [for s in google_secret_manager_secret.secret : s.secret_id]
}

output "research_lake_bucket" {
  value = google_storage_bucket.research_lake.name
}

output "bigquery_dataset" {
  value = google_bigquery_dataset.market.dataset_id
}

output "pubsub_topic_bars_raw" {
  value = google_pubsub_topic.bars_raw.id
}
