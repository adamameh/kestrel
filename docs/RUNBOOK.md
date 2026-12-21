# Kestrel Runbook

Status: Phase 0. No service runs and nothing trades yet. Sections marked
NOT BUILT describe where the procedure will live; do not rely on them.

## Halt all trading
NOT BUILT (Phase 1: Firestore kill-switch flags; Phase 8: executor honours them).

## Kill switches (global and per team)
NOT BUILT (Phase 1).

## Flatten all positions
NOT BUILT (Phase 8). Until then there is no executor and no positions.
Manual fallback for the paper account: the Alpaca paper dashboard.

## Rotate Alpaca paper keys
1. Generate new paper keys in the Alpaca paper dashboard.
2. Add a new version (value read from stdin, never on the command line):
   `gcloud secrets versions add alpaca-paper-key-id --data-file=-`
   `gcloud secrets versions add alpaca-paper-secret-key --data-file=-`
3. Restart consumers (Phase 8+), confirm health, then disable the old versions:
   `gcloud secrets versions disable <OLD_VERSION> --secret=<name>`
4. Revoke the old keys in Alpaca.

## Roll back
- Code: revert the commit on main; CI must pass before any deploy (deploys need owner approval).
- Infra: revert the Terraform change, `terraform plan`, review, then `apply` (owner only).
