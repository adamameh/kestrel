# Remote state in GCS (partial config). The bucket is created ONCE by hand,
# outside Terraform, so state never manages its own storage. Supply it at init:
#   terraform init -backend-config=backend.hcl
# See backend.hcl.example. CI runs `terraform init -backend=false`.
terraform {
  backend "gcs" {}
}
