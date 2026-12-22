# Kestrel Runbook

Status: Phase 3C. No service runs and nothing trades yet. Sections marked
NOT BUILT describe where the procedure will live; do not rely on them.

## Halt all trading
Kill switch only (no executor until Phase 8):
`uv run python scripts/kill_switch.py halt --scope global --reason "..."` (env below).

## Kill switches (global and per team)
STORE BUILT (Phase 3C: Firestore database `kestrel-control`, docs
`kill_switches/{scope}`). Executor wiring is Phase 8.
Env for every command:
`export KESTREL_MODE=paper KESTREL_GCP_PROJECT_ID=<project> KESTREL_AUDIT_LOG_BUCKET=<project>-kestrel-audit-log`
- Bootstrap once, after `terraform apply`:
  `uv run python scripts/seed_kill_switches.py` (dry run), then add `--apply`.
  It creates `halted=false` for `global`, research, web, trading, opportunities,
  ONLY where no doc exists. It never changes an existing doc.
- Status: `uv run python scripts/kill_switch.py status` (missing/malformed = HALTED).
- Halt: `... kill_switch.py halt --scope <global|team> --reason "..."`. The flag is
  written first; if the audit write fails it still halts and says so.
- Resume (owner only; no service account can write this database):
  `... kill_switch.py resume --scope <scope> --reason "..." --yes`.
- Or edit the doc in the Firestore console (database kestrel-control): a doc that
  is missing or not exactly `halted: false` (boolean) reads as HALTED.
How they behave:
- Scopes: `global`, plus one per team id. Global halts every team.
- Fail closed: a missing flag, a non-boolean value, an error, or a read slower
  than 2s counts as HALTED.
- Halted blocks entries, risk increases and agent actions.
- Halted NEVER blocks a flatten or a risk-reducing order (a partial close, a
  tightened stop, cancelling an entry order). Order kind is derived from position
  and order (`classify_order`); a flip through zero counts as an entry. An audit
  outage does not block them either (the failure goes to the fallback log).
- Every guard decision, halt and resume is written to the audit log.
- Agent runtime: the orchestrator refuses to start a run for a halted team, and
  the runtime re-checks before every LLM step and every tool call. A halt also
  blocks running an already-approved gated call; the approval stays unused.
- svc-ops can read kill switches but cannot set them (IAM cannot limit it to
  halt-only).

## Audit log
STORE BUILT (Phase 3C). Bucket `<project>-kestrel-audit-log`, one object per entry
under `entries/`, 90-day retention (NOT locked; lock decision before Phase 11).
- Writers have create + read only; nothing can overwrite or delete an entry
  while retention applies.
- If an append fails, the failure (actor, action, run_id, error type) goes to
  `audit-fallback.jsonl` in the working directory and to stderr, then the action
  fails closed. On Cloud Run the local file is ephemeral; stderr reaches Cloud Logging.
- Verify (read-only): `KESTREL_AUDIT_HEAD_BUCKET=<project>-kestrel-audit-head uv run python scripts/audit_checkpoint.py`.
- Checkpoint the head (as governance): run `gcloud auth application-default login
  --impersonate-service-account=kst-governance@<project>.iam.gserviceaccount.com`
  yourself, then add `--write`. It refuses to write if verification fails.

## Phase 3C cloud state (2026-12-22, reported by owner)
- `terraform apply`: 12 added, 0 destroyed. Firestore databases kestrel-control and
  kestrel-runtime, buckets kestrel-agent-518402-kestrel-audit-log and
  kestrel-agent-518402-kestrel-audit-head exist.
- Kill switches seeded (`seed_kill_switches.py --apply`): global, research, web,
  trading, opportunities, each `halted=false`.
- `scripts/smoke_stores.py`: ALL OK.
- Policy Troubleshooter API enabled (Terraform). IAM checks for kst-orchestrator:
  audit-log `storage.objects.delete` = NOT_GRANTED. Firestore database checks are
  not supported by the troubleshooter (INVALID_RESOURCE_NAME); static IAM review
  shows only the two database-conditioned grants. A real impersonated write test
  is still OPEN (docs/DECISIONS.md).

## Smoke test of the stores (owner, after apply)
`uv run python scripts/smoke_stores.py` (env as above). Touches only `smoke-*`
docs (deleted afterwards) and `smoke/<id>/` audit objects (kept until retention
allows deletion). Reads real kill switches; never writes them. Exit 0 = all ok.

## Agent approvals (gated tool calls)
STORE BUILT (Phase 3C: requests in `kestrel-runtime`, decisions in
`kestrel-control`, which only the owner can write). No UI until Phase 6.
- A gated call ends the run as `waiting_approval`; the tool has not run.
- The request shows the tool, its args, the agent's reason, and earlier tool
  results marked untrusted. Read those for prompt injection before approving.
- Reject, or let it expire (24h), and the tool never runs.

## Trade alerts and digest (Phase 4-ALERTS, NOT DEPLOYED)
Alerts are display only: they never place, change or cancel orders. Until a
strategy passes Phase 4 gates every alert is ALERT_ONLY (no order exists).
- Preview offline (fixtures, no network): `uv run python scripts/alerts_dry_run.py`
- Webhook secret `kestrel-slack-alerts-webhook`, readable only by `svc-alerts`
  (after you apply infra). Load or rotate it with the hidden prompt, by hand:
```sh
read -rs "v?Slack webhook URL: "; echo
printf '%s' "$v" | gcloud secrets versions add kestrel-slack-alerts-webhook --data-file=- --project=kestrel-agent-518402
unset v
```
  To rotate: create a new webhook in Slack, add it as above, restart the alerts
  service, disable the old version, then delete the old webhook in Slack.
- Send ONE test alert (fixture BUY labelled [TEST]) with your own ADC. Preview
  first without `--yes` (nothing is read or sent); the URL is never printed:
```sh
KESTREL_MODE=paper KESTREL_GCP_PROJECT_ID=kestrel-agent-518402 \
  uv run python -m scripts.send_test_alert --yes
```
  Output is only "test alert sent (HTTP 200)" or "NOT sent: <status/reason>".
  2026-12-21 (reported by owner): webhook stored in `kestrel-slack-alerts-webhook`;
  one [TEST] alert delivered, HTTP 200, verified in the channel.
- Mute alerts: there is no deployed sender yet. Once deployed, disable the
  current secret version (`gcloud secrets versions disable <V> --secret=kestrel-slack-alerts-webhook`);
  the sender then fails to load and alerts go only to stderr/audit. Muting alerts
  never affects trading or kill switches.
- A webhook URL must never be pasted into chat, logs, tickets or code.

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

## Check which Alpaca account is in which slot (owner, read-only)
Reads both pairs with your ADC and makes ONE `GET /v2/account` per pair on the
paper host. Prints only the last 4 characters of the account number and its status.
```sh
KESTREL_MODE=paper KESTREL_GCP_PROJECT_ID=kestrel-agent-518402 \
  uv run python scripts/check_alpaca_keys.py
```
Match each line to the account in the Alpaca dashboard. If the two lines show the
same account, or the wrong one, the slots are swapped: re-load the keys.

## Research lake (Phase 3B, owner runs network steps)
Local first, in `data/lake/` (gitignored). Uses ONLY the `alpaca-data-*` keys and a
GET-only market-data client (bars, corporate actions, calendar). Regular hours only,
raw prices; split adjustment is a DuckDB view (`bars_1m_split_adj`).
```sh
export KESTREL_MODE=paper KESTREL_GCP_PROJECT_ID=kestrel-agent-518402
uv run python -m kestrel_ingest probe                  # ~5 requests: SIP vs IEX, calendar, splits
uv run python -m kestrel_ingest estimate               # offline upper bound on requests
uv run python -m kestrel_ingest download --max-requests N   # refuses if the estimate > N (default 1000)
uv run python -m kestrel_ingest report                 # data-quality reports in data/lake/reports/
uv run python -m kestrel_ingest sync-command --project kestrel-agent-518402   # prints the upload command
```
- Re-running `download` is safe: finished years are skipped, the current year is
  re-fetched and merged with no duplicate rows. If it stops at the request cap,
  run it again to resume. Interrupted years are re-fetched in full.
- The sync command uploads only; it never deletes objects in the bucket. Old
  object versions are deleted 30 days after they stop being current (lifecycle rule).
- Query: `from kestrel_ingest.query import query; query(Path("data/lake"), "SELECT ...")`.

## Backtests as trials (Phase 4B, local only)

Every backtest is a trial recorded in the append-only trial registry
(`data/trials/ledger.jsonl`, audit mirror `data/trials/audit.jsonl`, gitignored).
It uses no network, cloud or broker. Register the hypothesis family once, then run:

    uv run python -m kestrel_validation register-family --id FAMILY \
        --counterparty "who is on the other side" --why-persists "why the edge persists"
    uv run python -m kestrel_validation run --spec SPEC.json --risk RISK.json \
        --start 2024-01-02 --end 2024-12-31 [--equity 100000] [--leverage 1]

- Exit 2: `config/backtest_costs.json` lacks `approved_by`/`approved_on` (owner approves costs).
- Exit 3: refused. Either the spec's `family_id` is not registered, its hypothesis differs from the registered one, or the window reaches the sealed holdout.
- Output goes to `data/backtests/<strategy>-<spec>-<costs>-<data>/stress_{1,2,3}x.json`, and each run appends one trial per cost level. The CLI prints the family and global trial counts.
- Indicators warm up inside the date range, so the first sessions may produce no entries.

### Sealed holdout
- Every lake date on or after `holdout_start` in `config/governance/holdout.json` (2025-06-18, frozen) is sealed. Research readers raise or clip, and `run_trial` refuses bars dated there. Only the promotion job (4D) reads it, once per candidate, through `kestrel_validation.promotion.open_holdout`.
- Reads are limited to one per family. A further read in the same family needs an owner-approved `holdout_extra_read` request naming the family and candidate. It is consumed once and logged, and each read also counts as a trial.
- Never edit the boundary to "get more data". Changing it needs the owner's approval and a matching test change.
- Ingest (download, quality reports) still sees the whole lake.

### Weekly trial cap and robustness runs (Phase 4C)
- The cap lives in `config/governance/trial_cap.json` (owner: 200 a week globally, 50 per family, ISO week UTC). Changing it is an owner edit to that file. If the file is deleted or invalid, every new trial is refused, which also works as a research halt that needs no code change.
- A refusal shows in `data/trials/audit.jsonl` as `refused: weekly trial cap reached ...` (action `harness.run_trial` or `trial_registry.trial`).
- `kestrel_validation.robustness.run_robustness` writes one `robustness` ledger entry per section: cost_stress, bootstrap, regimes, null, perturbation. Perturbed variants are ordinary trials. A perturbation sweep that does not fit the remaining weekly cap is refused whole.
- Regime periods: `config/governance/regimes.json`. A period may not reach the holdout start.

### Trial registry integrity
- Check: `TrialRegistry(...).verify(expected_head=...)`. Every read and append re-verifies the chain and fails closed on any edit, reorder or mid-chain deletion. Tail truncation is detectable only against a stored head hash.
- Never hand-edit `ledger.jsonl`. If it fails to verify, stop research runs and tell the owner.
- `ledger head differs from the audit-log anchor` means the ledger and `audit.jsonl` disagree: a truncated ledger, or an audit write that failed after a ledger write. Appends stay refused until the owner reconciles them.
- The registry location is fixed (`data/trials/`); there is no flag to point runs elsewhere.

### Promotion gates (Phase 4D, local only)
- Thresholds: `config/governance/gates.json` (owner, 2026-12-21). If it is missing or invalid, every gate is CANNOT_EVALUATE and nothing can pass. Deleting it also halts promotion without a code change.
- Evaluate a candidate (governance job): `kestrel_validation.promotion.evaluate_candidate(actor=..., trial_seq=..., trial_hash=...)` with the candidate's 1x trial entry from `data/trials/ledger.jsonl`. It reloads bars, actions and calendar from `data/lake/` and the cost model from `config/backtest_costs.json`. It replays the candidate, then re-runs every spec the family ever recorded on the candidate's window for PBO (fewer than 8 = CANNOT_EVALUATE). Robustness evidence must already be in the ledger (`run_robustness`).
- The sealed holdout is read only when every in-sample gate passes. That read uses the family's single read even if the holdout then fails or has too few trades.
- Results: hash-chained `data/gates/gates.jsonl`, anchored in `data/gates/audit.jsonl`. Never hand-edit either file. `gate ledger head differs from the audit-log anchor` or `gate ledger has an unreadable entry` means the files were changed: alerts fall back to ALERT_ONLY. Stop and tell the owner.
- Status: `kestrel_validation.gates.gate_status(strategy_id)` returns harness_passed, run_config_hash, shadow_start (the exchange date of the pass, which starts the 60-90 day paper shadow clock), paper_auto_enabled and revoked.
- PAPER_AUTO (paper orders, Phase 8) needs a gate pass, AND an owner approval `paper_auto_enable` with payload `{"strategy_id", "spec_hash", "run_config_hash"}` (the hash is in `gate_status`), decided by the owner named in `gates.json` `approved_by`, consumed through `promotion.enable_paper_auto` within 30 days of the decision, AND the executor running that same spec and run config (equity, risk buckets, leverage, costs). The approval is single use. It is void after any new evaluation or revocation of that strategy. Phase 8 prerequisite: these approvals move to the kestrel-control Firestore, owner-only via IAM. The Firestore flag stays reserved for Phase 11 live trading.
- Revoke a pass (fail safe, any governance actor): `promotion.revoke_gate(actor=..., strategy_id=..., reason=...)`. This also clears PAPER_AUTO. A revoked strategy may be evaluated again, but its candidate cannot read the holdout a second time, so today it cannot pass again (evaluate_candidate has no path for an owner-approved extra holdout read yet).

## GitHub repository
Private repo `github.com/adamameh/kestrel` (created 2026-12-20), all branches
pushed; default branch `main`. Only the owner pushes; agents never push or
change repo settings.

Push (owner, signed in with GitHub CLI: `gh auth login` via browser, then
`gh auth setup-git`; no tokens pasted):
```sh
git push origin <branch>        # one branch, e.g. phase-3-data
git push origin --all           # every local branch
```
- CI (`.github/workflows/ci.yml`: ruff, mypy, pytest, gitleaks over full history,
  terraform fmt/validate) runs on pushes to `main` and on pull requests. Pushing
  a phase branch alone does not run CI; open a PR to `main` to get it.
- `main` is updated by fast-forward from the finished phase branch
  (`git checkout main && git merge --ff-only phase-3-data`), then pushed.

## Roll back
- Code: revert the commit on main; CI must pass before any deploy (deploys need owner approval).
- Infra: revert the Terraform change, `terraform plan`, review, then `apply` (owner only).

## Current cloud state (as of 2026-12-20, Phase 3A, reported by owner)
- Project `kestrel-agent-518402`, us-central1. Terraform state in `gs://kestrel-agent-518402-tfstate`.
- Applied: 29 resources (7 APIs, 12 service accounts, 4 secrets, 4 secret-level
  read grants, Firestore `(default)`, research-lake bucket). Post-apply plan: no changes.
- Secrets `alpaca-paper-key-id`, `alpaca-paper-secret-key`, `alpaca-data-key-id`,
  `alpaca-data-secret-key`: version 1 enabled. Nothing reads them yet (no services deployed).
- Live IAM verified by owner (2026-12-20): each secret has exactly one
  secret-level reader. `alpaca-paper-*` -> `svc-executor`, `alpaca-data-*` -> `svc-ingest`.
  (Project Owner can also read them through the Owner role.)
- Nothing runs: no Cloud Run, Scheduler, Pub/Sub or BigQuery.
- Kill-switch flags are NOT seeded in Firestore yet (Phase 3C).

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

## Phase 4E: move the holdout behind IAM (owner runs every step, in order)
P=kestrel-agent-518402. Research identities get NO lake read until step 7.
STATUS: Phase 4E steps 0-6 done 2026-12-22; steps 7-9 (research lake read + wall test) scheduled after 2026-12-29 once soft-deleted holdout objects expire.
0. infra/terraform.tfvars (gitignored): add `owner_member = "user:<your email>"` (used only
   while wall_test = true) and `alert_email = "<your email>"` (governance alerts). Then
   `cd infra && terraform plan -out=tfplan` (review), `terraform apply tfplan`.
1. `uv run python scripts/split_holdout.py` (local; writes data/lake_split/research
   and data/lake_split/holdout/batch-0001).
2. `gcloud storage rsync --recursive --no-clobber data/lake_split/holdout/batch-0001 gs://$P-kestrel-holdout/batch-0001`
3. `uv run python scripts/verify_upload.py --tree data/lake_split/holdout/batch-0001 --bucket $P-kestrel-holdout --prefix batch-0001/ --other-prefixes-ok` -> VERIFIED.
4. `gcloud storage rsync --recursive --delete-unmatched-destination-objects data/lake_split/research gs://$P-kestrel-research-lake/lake`
   (the one sync that deletes: it removes the holdout objects from the research bucket).
5. `uv run python scripts/verify_upload.py --tree data/lake_split/research --bucket $P-kestrel-research-lake --prefix lake/ --noncurrent`
   It lists the WHOLE bucket. Run each printed `gcloud storage rm ...#<generation>`;
   remove any reported object outside lake/; repeat until VERIFIED.
6. Only after 3 and 5 say VERIFIED, replace the local lake:
   `mv data/lake data/lake_full_TO_DELETE && mv data/lake_split/research data/lake`
   `uv run python scripts/split_holdout.py --check data/lake` (must report 0 files)
   `rm -rf data/lake_full_TO_DELETE data/lake_split`
7. tfvars: `grant_research_lake_read = true`, `wall_test = true`; plan + apply.
8. Grant kst-governance and kst-promotion just in time (below), then
   `uv run python scripts/prove_governance_wall.py --expect-lake-read --with-promotion` -> every line PASS.
   Revoke both grants (below).
9. tfvars: `wall_test = false`; plan + apply (removes research/orchestrator TokenCreator).

### Just-in-time impersonation: kst-governance and kst-promotion (no standing grant)
You hold no TokenCreator on any SA. Around EVERY governance run, grant, run, revoke:
    ME="user:<your email>"
    gcloud iam service-accounts add-iam-policy-binding kst-governance@$P.iam.gserviceaccount.com \
      --member="$ME" --role=roles/iam.serviceAccountTokenCreator
    # evaluate (holdout read) and the wall test also need kst-promotion:
    gcloud iam service-accounts add-iam-policy-binding kst-promotion@$P.iam.gserviceaccount.com \
      --member="$ME" --role=roles/iam.serviceAccountTokenCreator
    # ... run the governance job / wall test (wait a minute or two for IAM) ...
    gcloud iam service-accounts remove-iam-policy-binding kst-governance@$P.iam.gserviceaccount.com \
      --member="$ME" --role=roles/iam.serviceAccountTokenCreator
    gcloud iam service-accounts remove-iam-policy-binding kst-promotion@$P.iam.gserviceaccount.com \
      --member="$ME" --role=roles/iam.serviceAccountTokenCreator
Check nothing is left (both must show no TokenCreator binding):
    gcloud iam service-accounts get-iam-policy kst-governance@$P.iam.gserviceaccount.com
    gcloud iam service-accounts get-iam-policy kst-promotion@$P.iam.gserviceaccount.com
Terraform does not manage these bindings; apply neither adds nor removes them.

### Governance job (the one entry point; refuses unless it runs as kst-governance)
JIT grant first (above): kst-governance for drain; kst-governance + kst-promotion for evaluate.
    uv run python scripts/governance_job.py drain            # decide research submissions
    uv run python scripts/governance_job.py evaluate --seq N --hash H   # gates + holdout read
drain exit 1 = stopped on an undecided message (left queued; fix the cause, rerun).
"deferred" messages (dependency not recorded yet) come back after a 60-600 s back-off;
after 20 deliveries they go to kestrel-trial-submissions-dead (alert email fires). Inspect:
    gcloud pubsub subscriptions pull kestrel-trial-submissions-dead-hold --limit=10
(without --auto-ack: read only). Republishing a dead letter is a manual owner decision.
The governance audit chain is under governance/ in the audit-log bucket; checkpoint it with
`uv run python scripts/audit_checkpoint.py --prefix governance/`.

### Sealed bucket policies (ledger, holdout, audit-head)
Terraform owns these bucket IAM policies authoritatively: projectOwner on the legacy
owner roles plus the explicit grants; no projectViewer/projectEditor. A grant added by
hand is removed at the next apply. Check:
    gcloud storage buckets get-iam-policy gs://$P-kestrel-holdout
    gcloud storage buckets describe gs://$P-kestrel-holdout --format="yaml(uniform_bucket_level_access,public_access_prevention)"

### New holdout data (later downloads)
Never overwrite holdout objects (the retention policy refuses anyway). Rows dated
after the last batch become a NEW batch: `batch-000N/` with its own split_manifest.json,
uploaded with `--no-clobber` and verified with `verify_upload.py --prefix batch-000N/
--other-prefixes-ok`. The promotion merge refuses duplicate bars or session days across
batches. A tool to build batch N from fresh ingest is not written yet (follow-up).

If a ledger append crashes between object create and checkpoint write, every later
append fails closed: verify the chain, then the owner rewrites ledgers/<name>-head.json.
