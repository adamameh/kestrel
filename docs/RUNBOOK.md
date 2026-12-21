# Kestrel Runbook

Status: Phase 2. No service runs and nothing trades yet. Sections marked
NOT BUILT describe where the procedure will live; do not rely on them.

## Halt all trading
NOT BUILT. The kill-switch logic exists (Phase 1, see below); the Firestore store and the executor honouring it (Phase 8) do not.

## Kill switches (global and per team)
LOGIC BUILT, NOT WIRED (Phase 1: `kestrel_core.kill_switch`, in-memory store only;
the Firestore store and the executor wiring are still NOT BUILT).
How they behave:
- Scopes: `global`, plus one per team id. Global halts every team.
- Fail closed: a missing flag or an unreachable store counts as HALTED. Every
  team needs an explicit `false` flag before it can act.
- Halted blocks entries, risk increases and agent actions.
- Halted NEVER blocks a flatten or a risk-reducing order (a partial close, a
  tightened stop, cancelling an entry order). Order kind is derived from position
  and order (`classify_order`); a flip through zero counts as an entry.
- Every guard decision, halt and resume is written to the audit log.
- Agent runtime (Phase 2, in-process only): the orchestrator refuses to start a
  run for a halted team, and the runtime re-checks before every LLM step and
  every tool call, so a halt stops a running agent at its next step. A halt also
  blocks running an already-approved gated call; the approval stays unused.

## Agent approvals (gated tool calls)
LOGIC BUILT, NOT WIRED (Phase 2: in-memory queue, no UI until Phase 6).
- A gated call ends the run as `waiting_approval`; the tool has not run.
- The request shows the tool, its args, the agent's reason, and earlier tool
  results marked untrusted. Read those for prompt injection before approving.
- Reject, or let it expire (24h), and the tool never runs.

## Flatten all positions
NOT BUILT (Phase 8). Until then there is no executor and no positions.
Manual fallback for the paper account: the Alpaca paper dashboard.

## Load or rotate Alpaca keys (owner only, by hand)
Two separate Alpaca paper accounts, four secrets, one reader each:
- `alpaca-paper-key-id`, `alpaca-paper-secret-key`: trading account, readable only by `svc-executor`.
- `alpaca-data-key-id`, `alpaca-data-secret-key`: data-only account, readable only by `svc-ingest`.
- The project Owner (you) can also read them. Agents and the Command Center never can.

Hidden prompt (zsh). The value is never echoed, never on the command line or in
history, never in a file; `printf` is a builtin so it never appears in `ps`:
```sh
for s in alpaca-paper-key-id alpaca-paper-secret-key alpaca-data-key-id alpaca-data-secret-key; do
  read -rs "v?Value for $s: "; echo
  printf '%s' "$v" | gcloud secrets versions add "$s" --data-file=- --project=kestrel-agent-518402
  unset v
done
```
Check without revealing: `gcloud secrets versions list <name> --project=kestrel-agent-518402`.
To rotate: run the loop again with new keys, restart consumers (Phase 3B+), then
`gcloud secrets versions disable <OLD_VERSION> --secret=<name>` and revoke the old keys in Alpaca.

## GitHub repository
Intended repo: `kestrel`, **private**. It does not exist yet. The owner creates
it and pushes; agents do not create repos or push.

## Roll back
- Code: revert the commit on main; CI must pass before any deploy (deploys need owner approval).
- Infra: revert the Terraform change, `terraform plan`, review, then `apply` (owner only).

## Current cloud state (as of 2026-12-20, Phase 3A, reported by owner)
- Project `kestrel-agent-518402`, us-central1. Terraform state in `gs://kestrel-agent-518402-tfstate`.
- Applied: 29 resources (7 APIs, 12 service accounts, 4 secrets, 4 secret-level
  read grants, Firestore `(default)`, research-lake bucket). Post-apply plan: no changes.
- Secrets `alpaca-paper-key-id`, `alpaca-paper-secret-key`, `alpaca-data-key-id`,
  `alpaca-data-secret-key`: version 1 enabled. Nothing reads them yet (no services deployed).
- Nothing runs: no Cloud Run, Scheduler, Pub/Sub or BigQuery.
- Kill-switch flags are NOT seeded in Firestore yet (Phase 3B).

## GCP bootstrap (project kestrel-agent-518402, us-central1) - DONE 2026-12-20
Every command here changes cloud state, except `terraform plan`. Only the owner
runs them, by hand.

```sh
gcloud auth application-default login
gcloud auth application-default set-quota-project kestrel-agent-518402

# One-time Terraform state bucket, created by hand outside Terraform:
gcloud storage buckets create gs://kestrel-agent-518402-tfstate --project=kestrel-agent-518402 \
  --location=us-central1 --uniform-bucket-level-access --public-access-prevention
gcloud storage buckets update gs://kestrel-agent-518402-tfstate --versioning

cd infra
cp backend.hcl.example backend.hcl
cp terraform.tfvars.example terraform.tfvars
terraform init -backend-config=backend.hcl
terraform plan -out=tfplan        # share the output for review before apply
terraform apply tfplan            # owner only, after review
```
Then load the keys (see "Load or rotate Alpaca keys").

Known first-apply issues: if the project already has a Firestore database or
App Engine app, `google_firestore_database` must be imported instead of created;
newly enabled APIs can take a few minutes to propagate (re-run plan/apply).

Firestore tainted after an API-propagation error (seen on the 2026-12-20 first
apply): the create call failed while the API was still propagating, but the
database was in fact created, so Terraform marked it tainted. The next plan
would then try to REPLACE Firestore (delete protection blocks the destroy, but
never apply a plan that replaces Firestore). Fix, owner only:
1. Confirm the database exists (read-only):
   `gcloud firestore databases describe --database='(default)' --project=kestrel-agent-518402`
2. `terraform untaint google_firestore_database.default`
3. `terraform plan` must show no changes before you do anything else.
