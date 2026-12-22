terraform {
  required_version = ">= 1.7.0" # removed blocks (Phase 4E migration)

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
  }
}
