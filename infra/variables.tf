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
  description = "Phase 4E: temporarily let owner_member impersonate team-research, svc-research and orchestrator for the impersonation test (kst-promotion is granted just in time, see RUNBOOK). Set back to false and apply after the test."
  type        = bool
  default     = false
}

variable "alert_notification_channels" {
  description = "Phase 4E: Cloud Monitoring notification channel ids for governance alerts (dead letters, drain behind). Empty = alerts show in the console only."
  type        = list(string)
  default     = []
}
