variable "project_id" {
  description = "Existing GCP project to deploy into. Terraform does not create the project."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "project_id must be a valid GCP project ID."
  }
}

variable "region" {
  description = "Single region for all regional resources."
  type        = string
  default     = "us-central1"
}

variable "name_prefix" {
  description = "Prefix for service account IDs."
  type        = string
  default     = "kst"
}

variable "grant_research_lake_read" {
  description = "Phase 4E: give team-research and svc-research objectViewer on the research lake. Set true ONLY after the holdout objects and their noncurrent versions are gone from it (RUNBOOK)."
  type        = bool
  default     = false
}

variable "owner_member" {
  description = "Phase 4E: the owner principal allowed to impersonate kst-governance and kst-promotion, e.g. \"user:<email>\". Set in terraform.tfvars (gitignored). Empty = no impersonation grants."
  type        = string
  default     = ""

  validation {
    condition     = var.owner_member == "" || can(regex("^user:[^@\\s]+@[^@\\s]+$", var.owner_member))
    error_message = "owner_member must be empty or user:<email> (a human, never a service account or group)."
  }
}

variable "wall_test" {
  description = "Phase 4E: temporarily let owner_member impersonate team-research, svc-research and orchestrator for the impersonation test (kst-governance and kst-promotion are granted just in time, see RUNBOOK). Set back to false and apply after the test."
  type        = bool
  default     = false
}

variable "alert_email" {
  description = "Phase 4E: owner email for governance alerts (dead letters, drain behind). Set ONLY in the gitignored terraform.tfvars. Empty = alerts show in the console only."
  type        = string
  default     = ""
  sensitive   = true

  validation {
    condition     = var.alert_email == "" || can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.alert_email))
    error_message = "alert_email must be an email address or empty."
  }
}

variable "forecast_image_digest" {
  description = "Phase 5A.2b: digest of the forecast image printed by the build. Empty = no jobs (first apply). Changing it is how a new version is deployed."
  type        = string
  default     = ""

  validation {
    condition     = var.forecast_image_digest == "" || can(regex("^sha256:[0-9a-f]{64}$", var.forecast_image_digest))
    error_message = "forecast_image_digest must be empty or sha256:<64 hex>; tags are not accepted."
  }
}

variable "forecast_schedules_live" {
  description = "Phase 5A.2b: unpause ingest, govern and forecast, and arm the silence alert. Only after the go-live checklist (RUNBOOK)."
  type        = bool
  default     = false
}

variable "forecast_digest_live" {
  description = "Phase 5A.2b: unpause the Slack digest. Only after the owner approved the DRY RUN post."
  type        = bool
  default     = false
}
