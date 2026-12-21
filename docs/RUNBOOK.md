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

## Rotate Alpaca paper keys (only once a GCP project exists)
1. Generate new paper keys in the Alpaca paper dashboard.
2. Add a new version (value read from stdin, never on the command line):
   `gcloud secrets versions add alpaca-paper-key-id --data-file=-`
   `gcloud secrets versions add alpaca-paper-secret-key --data-file=-`
3. Restart consumers (Phase 8+), confirm health, then disable the old versions:
   `gcloud secrets versions disable <OLD_VERSION> --secret=<name>`
4. Revoke the old keys in Alpaca.

## GitHub repository
Intended repo: `kestrel`, **private**. It does not exist yet. The owner creates
it and pushes; agents do not create repos or push.

## Roll back
- Code: revert the commit on main; CI must pass before any deploy (deploys need owner approval).
- Infra: revert the Terraform change, `terraform plan`, review, then `apply` (owner only).

## Later: when I have a GCP project
There is no GCP project yet. Nothing in this section has been run. Every
command here except `terraform plan` changes cloud state and is run only by the
owner, by hand.

```sh
export PATH="$HOME/.local/bin:$PATH"
gcloud auth application-default login

# One-time Terraform state bucket, created by hand outside Terraform:
gcloud storage buckets create gs://YOUR_PROJECT-kestrel-tfstate --project=YOUR_PROJECT \
  --location=us-central1 --uniform-bucket-level-access --public-access-prevention
gcloud storage buckets update gs://YOUR_PROJECT-kestrel-tfstate --versioning

cd infra
cp backend.hcl.example backend.hcl            # fill in bucket
cp terraform.tfvars.example terraform.tfvars  # fill in project_id
terraform init -reconfigure -backend-config=backend.hcl
terraform plan -out=tfplan                    # review carefully
terraform apply tfplan

# Paper key values: paste the value, then Ctrl-D. Never put it on the command line.
gcloud secrets versions add alpaca-paper-key-id --data-file=-
gcloud secrets versions add alpaca-paper-secret-key --data-file=-
```

Known first-apply issues: if the project already has a Firestore database or
App Engine app, `google_firestore_database` must be imported instead of created;
newly enabled APIs can take a few minutes to propagate (re-run plan/apply).
