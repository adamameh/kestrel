# Kestrel Runbook

Status: Phase 4E. No service runs and nothing trades yet. Sections marked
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
- Verify (read-only): `uv run python scripts/audit_checkpoint.py` (needs `KESTREL_GCP_PROJECT_ID` and
  `KESTREL_AUDIT_LOG_BUCKET`); add `--prefix governance/` for the governance job's own chain.
- Checkpoint the head (as governance): run `gcloud auth application-default login
  --impersonate-service-account=kst-governance@<project>.iam.gserviceaccount.com`
  yourself, then add `--write`. It refuses to write if verification fails.
- Each chain has its own create-only checkpoints, `heads/audit/entries/` and `heads/audit/governance/` in
  the governance-ledger bucket (F03). Before F03 both chains shared one overwritten `head.json`.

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
- `download` refuses dates from 2025-06-18 on, so pass `--end 2025-06-17` or earlier. Dates from
  2026-12-21 go only to `data/forward/`, which the forecast job fills (below).
- Query: `from kestrel_ingest.query import query; query(Path("data/lake"), "SELECT ...")`.

## Forecast rehearsal (Phase 5A.2, local, NOT counted)
No orders, LLM, Slack posts or cloud writes. `run` reads the `alpaca-data-*` keys and market data.
```sh
export KESTREL_MODE=paper KESTREL_GCP_PROJECT_ID=kestrel-agent-518402
uv run python -m kestrel_validation.ladder      # pre-holdout data; reports in data/forecast_research/
# After a crash run it again: finished walks are reused from data/forecast_research/checkpoints/.
# Read-only: where EGARCH's old arithmetic first overflowed, and whether the data looks faulty:
#   uv run python -m kestrel_validation.ladder_diagnose
# Only if the ladder's window, refit or data length changes (simulation, 1-2 hours):
#   uv run python -m kestrel_validation.ladder_calibration --reps 500 --margin 2 --phase 4
uv run python -m scripts.forecast_job freeze    # writes config/forecasters/ and forecast_events.json: review
uv run python -m scripts.forecast_job init      # registers them in data/forecast_rehearsal/
uv run python -m scripts.forecast_job run       # every session, 20 to 60 minutes after the close
```
- `run` is safe to repeat. After close + 60 minutes it only resolves; that session is missed.
- Outcomes are final one session later, so the newest session always shows as unresolved.
- A session with broken data blocks its symbol until the data is repaired. If it cannot be:
  add `{"symbol", "session", "approved_by", "approved_on"}` to
  `config/governance/forecast_exclusions.json`, commit, and `run` again after the next close.
  It is refused if the fixed rule finds no fault or the session is already scored.
- To stop: do not run it. There is no scheduler yet.
- `freeze` refuses to overwrite: a refit is a new version and a new trial.
- `ForecastIntegrityError`: the ledger was edited or a write was interrupted. Nothing more is
  accepted. Keep the folder for inspection and start a new rehearsal elsewhere.

## Backtests as trials (governance runs them all, Phase 4E)
Every backtest is a trial in the append-only registry (GCS, `trials/` in the
governance-ledger bucket). Research submits family, `trial_request` and `robustness_request`
messages on Pub/Sub; the governance job's `drain` runs them (below).
- `python -m kestrel_validation register-family` and `run` do NOT work with the current
  `config/governance/stores.json` (gcs backend): they fail with `StoreConfigError`. No research submit CLI exists
  yet (Phase 5B).
- `config/backtest_costs.json` must carry `approved_by`/`approved_on`.

### Diagnostics (F56, reports only, never gates)
- Every research run also writes `diagnostics.json`: profit by time of entry, the result without the
  best days, per-trade figures, and whether the spec uses volume (not live-comparable).
- From the main checkout, read-only, pre-holdout data, no trial spent:
  `uv run python -m kestrel_validation.references` (buy-and-hold and 50/200 crossover, before costs;
  `--start`, `--end`) and `uv run python -m kestrel_validation.band_touch`.
  `uv run python -m kestrel_validation.loss_diagnostics` gives per-day QLIKE, power, bias, ageing and the
  decay limits (docs/FORECAST_RULES.md); `--recorded` uses the committed reports only.

### Sealed holdout
- Every lake date on or after `holdout_start` in `config/governance/holdout.json` (2025-06-18, frozen) is sealed. Research readers raise or clip, and `run_trial` refuses bars dated there. Only the promotion job (4D) reads it, once per candidate, through `kestrel_validation.promotion.open_holdout`.
- Reads are limited to one per family. A further read in the same family needs an owner-approved `holdout_extra_read` request naming the family and candidate. It is consumed once and logged, and each read also counts as a trial.
- Never edit the boundary to "get more data". Changing it needs the owner's approval and a matching test change.
- Ingest (download, quality reports) still sees the whole lake.

### Weekly trial cap and robustness runs (Phase 4C)
- The cap lives in `config/governance/trial_cap.json` (owner: 200 a week globally, 50 per family, ISO week UTC). Changing it is an owner edit to that file. If the file is deleted or invalid, every new trial is refused, which also works as a research halt that needs no code change.
- A refusal is audited as `refused: weekly trial cap reached ...` (action `harness.run_trial` or `trial_registry.trial`), under `governance/` in the audit-log bucket.
- `kestrel_validation.robustness.run_robustness` writes one `robustness` ledger entry per section: cost_stress, bootstrap, regimes, null, perturbation. Perturbed variants are ordinary trials. A perturbation sweep that does not fit the remaining weekly cap is refused whole.
- Regime periods: `config/governance/regimes.json`. A period may not reach the holdout start.

### Ledger integrity (trials and gates)
- Both ledgers are object chains anchored by create-only checkpoints, one per entry, under
  `heads/trials/` and `heads/gates/` in the governance-ledger bucket (F03). Every read and append re-verifies
  and fails closed. Never hand-edit an object.
- If verification fails or the head disagrees: stop governance runs, verify the chain, then
  the owner reconciles the checkpoint. A crash between object create and checkpoint write
  causes exactly this.

### One-time copy of the old checkpoints (F03) - DONE 2026-12-23, never needed again
Run by the owner (New York time): just-in-time grant on kst-governance only at 22:06, removed 22:15;
the account then had no bindings at all. `governance_job.py copy-heads`, dry run and `--apply`: 0 trial
entries, 0 gate entries, no old audit checkpoint, "nothing left to copy". No old checkpoint had ever
been written: the audit-head bucket is empty.
`audit_checkpoint.py` the same evening: `entries/` chain ok, 2 entries, head `63e7edf35885...`;
`governance/` chain ok, 10 entries, head `3d25745c1308...`; "last checkpoint: none" for both, which is
right until someone runs it with `--write`.

### Promotion gates (Phase 4D/4E)
- Thresholds: `config/governance/gates.json`. Missing or invalid means every gate is
  CANNOT_EVALUATE; deleting it halts promotion without a code change.
- Evaluate a candidate: `scripts/governance_job.py evaluate --seq N --hash H` (below), with
  the candidate's 1x trial entry. It replays the candidate, re-runs the family for PBO (fewer
  than 8 = CANNOT_EVALUATE) and recomputes robustness evidence.
- The holdout is read only when every in-sample gate passes. That uses the family's single
  read even if the holdout then fails or has too few trades.
- A pass starts the 60-90 day paper shadow clock; it does not enable PAPER_AUTO, which also
  needs the owner's `paper_auto_enable` approval (strategy_id, spec_hash, run_config_hash;
  single use, 30 days).
- Revoke a pass / enable PAPER_AUTO: NOT BUILT as a command. `promotion.revoke_gate` and
  `promotion.enable_paper_auto` exist, but `governance_job.py` only has drain and evaluate
  (DECISIONS F33). To stop activity now, use the kill switch.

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
- CI (`.github/workflows/ci.yml`: ruff, mypy, pytest, gitleaks, terraform
  fmt/validate) runs on every branch push with the fast tests (`-m "not slow"`). The
  full suite runs on pushes to `main` and nightly (07:00 UTC, default branch).
- `main` is updated by fast-forward from the finished phase branch
  (`git checkout main && git merge --ff-only phase-3-data`), then pushed.

## Tests
While working: `uv run pytest -m "not slow" -q`. Before a commit: `uv run pytest -q`
(about 14 minutes; CI runs it on `main` and nightly).

## Roll back
- Code: revert the commit on main; CI must pass before any deploy (deploys need owner approval).
- Infra: revert the Terraform change, `terraform plan`, review, then `apply` (owner only).

## Cloud state (owner reports; project kestrel-agent-518402, us-central1)
- Terraform state in `gs://kestrel-agent-518402-tfstate`. Applied through Phase 4E step 6.
- Firestore `(default)`, `kestrel-control`, `kestrel-runtime`; audit-log, audit-head,
  research-lake, holdout and governance-ledger buckets; Pub/Sub trial submissions.
- Each Alpaca secret has exactly one secret-level reader (`alpaca-paper-*` -> `svc-executor`,
  `alpaca-data-*` -> `svc-ingest`). Kill switches seeded `halted=false` (2026-12-22).
- Nothing runs: no Cloud Run or Scheduler.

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
STATUS: steps 0-6 done 2026-12-22 (commands in decisions_archive.md). Steps 7-9 are
scheduled after 2026-12-29, once soft-deleted holdout objects expire.
7. tfvars: `grant_research_lake_read = true`, `wall_test = true`; plan + apply.
8. Grant kst-governance and kst-promotion just in time (below), then
   `uv run python scripts/prove_governance_wall.py --expect-lake-read --with-promotion` -> every line PASS.
   Revoke both grants (below).
9. tfvars: `wall_test = false`; plan + apply (removes research/orchestrator TokenCreator).

### Default accounts must hold no project role (F60)
Kestrel uses no default account (Compute, Cloud Build, App Engine), but Google gives them broad roles
by itself when some services are enabled (seen 2026-12-23).
**Repeat this check after enabling any Google service, by hand or by an apply that changes
`google_project_service`, and whenever the alert email "default account given a project role" arrives.**
It is step 2 of the 5A.2b section below: the command must print nothing; remove what it prints.
The alert covers project roles only, not roles on one bucket or job.

Applied 2026-12-23 22:33 New York (1 added, 0 changed, 0 destroyed). Live test PASSED the same evening:
granted 22:41:59, email 22:42, removed 22:43:17; the final check printed nothing. An earlier grant at
22:33:53 was removed at about 22:40 and no email ever came for it.
**A new log alert can miss events just after its apply:** this one missed a grant about 20 seconds after and
caught one about 8 minutes after. Wait 10 minutes before testing a new alert, and check by hand
(the command in step 2 below) for anything that happened in between.

To repeat the live test (owner):
```sh
P=kestrel-agent-518402
M=serviceAccount:340924191830-compute@developer.gserviceaccount.com
gcloud projects add-iam-policy-binding $P --condition=None --member=$M --role=roles/browser
# wait for the email, 15 minutes at most, then remove the role in every case:
gcloud projects remove-iam-policy-binding $P --condition=None --member=$M --role=roles/browser
```
Then run the check: it must print nothing. No email within 15 minutes means the test failed.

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
The official forecast ledger uses the same file on Cloud Run, never impersonating:
    python -m scripts.governance_job forecast-govern     # the scheduled job
    ... forecast-init | forecast-verify | forecast-repair --seq N --hash H   # owner, one-off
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

### New holdout data: none
The holdout is closed: it ends 2026-12-18 (`holdout_end`). Data from 2026-12-21 is the forward
lane and never becomes a holdout batch; the merge refuses a batch holding later rows.

## Phase 5A.2b: official forecast jobs (owner runs every step, in order)
STATUS 2026-12-23: steps 1 to 9 done by the owner, live since 19:10 New York; step 10 (Slack) is pending (live state in STATUS.md).
Jobs: `kestrel-forecast-{ingest,govern,forecast,digest}`, every 10 minutes 13:00-17:59 New York.

**Part A (steps 1-6) may run before the rehearsal passes** (owner, 2026-12-23): every schedule stays
paused and no ledger exists. **Part B (steps 7-10) waits until the local rehearsal has passed**
(F44: a real same-day download; passed 2026-12-23). Never run `forecast-init` or unpause before that.

Every step uses these, from the repository root of the branch being deployed:
```sh
P=kestrel-agent-518402 R=us-central1
V=/Users/adam/kestrel/infra/terraform.tfvars      # gitignored; also holds alert_email
export KESTREL_MODE=paper KESTREL_GCP_PROJECT_ID=$P
```

#### Part A: infrastructure, everything paused (done 2026-12-23)
1. **Apply 1** (`forecast_image_digest` not set: registry, accounts, buckets, queue, alerts; no jobs):
   ```sh
   terraform -chdir=infra plan -no-color -var-file=$V -out=tfplan | tee infra/tfplan.txt
   ```
   Expect **30 to add, 0 to change, 0 to destroy**; anything else: stop. Then apply exactly that plan:
   `terraform -chdir=infra apply tfplan`
   New APIs may need a few minutes; if it fails on that, plan and apply again.
2. **No default account may hold a broad role** (enabling APIs can create one). Must print nothing:
   ```sh
   gcloud projects get-iam-policy $P --flatten='bindings[].members' \
     --filter='bindings.members~"compute@developer|@cloudbuild.gserviceaccount.com|@appspot"' \
     --format='table(bindings.role,bindings.members)'
   ```
   An Editor or Cloud Build role there could change the govern job: remove it before going on.
   Leave Google's `service-...@gcp-sa-...` agents alone.
   Found and removed by the owner on 2026-12-23, after apply 1 (Kestrel uses neither account):
   `roles/editor` on `340924191830-compute@developer.gserviceaccount.com` and
   `roles/cloudbuild.builds.builder` on `340924191830@cloudbuild.gserviceaccount.com`. If one returns:
   ```sh
   gcloud projects remove-iam-policy-binding $P --condition=None \
     --member="serviceAccount:ACCOUNT" --role="ROLE"
   ```
   `gcloud storage buckets get-iam-policy gs://$P-kestrel-forward` must show four conditions.
3. **Build** one commit (it must contain the secret filter, F59), with its own build config:
   ```sh
   C=$(git rev-parse HEAD); D=$(mktemp -d)
   git archive --format=tar.gz -o $D/src.tgz $C
   tar -xzf $D/src.tgz -C $D infra/image/cloudbuild.yaml
   gcloud builds submit $D/src.tgz --project=$P --config=$D/infra/image/cloudbuild.yaml \
     --substitutions=_COMMIT=$C --gcs-source-staging-dir=gs://$P-kestrel-build-source/source
   gcloud artifacts docker images describe $R-docker.pkg.dev/$P/kestrel-jobs/forecast:$C \
     --format='value(image_summary.digest)'
   ```
   Tags cannot be moved: a commit builds once.
4. **Apply 2**, outside 13:00-17:59 New York (a new schedule may be live for a moment before it is
   paused): add `forecast_image_digest = "sha256:..."` to the tfvars file and leave
   `forecast_schedules_live` and `forecast_digest_live` out. Plan and apply as in step 1; expect
   **12 to add** (4 jobs, 4 invoker grants, 4 schedules), 0 to change, 0 to destroy.
   Then all four must read PAUSED, and the retry count must be empty or 0 (0 is Google's default
   and is not shown), and a fresh plan must say "No changes":
   ```sh
   gcloud scheduler jobs list --location=$R --project=$P \
     --format='table(name.basename(),state,retryConfig.retryCount:label=RETRIES)'
   ```
5. **Seed the switch** (creates only what is missing): `uv run python scripts/seed_kill_switches.py`,
   then again with `--apply`. `uv run python scripts/kill_switch.py status` must show global and forecasting not halted.
6. **Access check**, once per account; every line must say PASS:
   ```sh
   run() { gcloud run jobs execute kestrel-forecast-$1 --project=$P --region=$R --wait --args="$2"; }
   run ingest   scripts.forecast_cloud,check-access,--job,ingest
   run forecast scripts.forecast_cloud,check-access,--job,forecast
   run digest   scripts.forecast_cloud,check-access,--job,digest
   run govern   scripts.governance_job,forecast-check-access
   gcloud logging read 'resource.type="cloud_run_job" AND jsonPayload.kestrel_event="access"' \
     --project=$P --freshness=1h --limit=200 --format='value(jsonPayload.message)'
   ```
   Stop here until the rehearsal has passed.

#### Part B: only after the rehearsal passed
7. **Smoke test** (passed 2026-12-23) on a session day, 20 to 60 minutes after the close, before the ledger exists:
   - `run ingest scripts.forecast_cloud,ingest` seals the day.
   - `run govern scripts.governance_job,forecast-govern` must fail, with a `not_initialised`
     email: this proves the alerts reach you.
   - Halt `forecasting`, `run forecast scripts.forecast_cloud,forecast`: it logs "forecasting is
     halted" and publishes nothing. Resume.
   - Run `govern` once only: it fails and emails the first time each day, then exits 0. The halt test
     logs nothing unless ingest sealed the day and it is still within 60 minutes of the close.
   - `kill_switch.py` needs `KESTREL_AUDIT_LOG_BUCKET=$P-kestrel-audit-log` to audit and to resume.
8. **Start the ledger** (done 2026-12-23; never needed again), more than 60 minutes after the close (earlier, that day itself is recorded as
   missed) and only if step 9 follows before the next close: `run govern scripts.governance_job,forecast-init`, then
   `run govern scripts.governance_job,forecast-verify`: 6 forecasters, 14 trials, status ok.
   If init was interrupted, run it again (repair the checkpoint first if verify asks for it).
9. **Go live** (done 2026-12-23: 0 added, 4 changed, 0 destroyed) before the next close: `forecast_schedules_live = true`; plan, apply. Repeat the
   schedule list from step 4: three ENABLED, digest PAUSED, retries empty or 0.
10. **Slack** (PENDING): once a scoreboard exists, `run digest scripts.forecast_cloud,digest,--dry-run-post`.
    Approve that post, then `forecast_digest_live = true`; plan, apply.

### Operating the forecast jobs
- **Secrets in output**: job logs, alert emails (built from those logs) and Slack messages pass a
  filter that prints `[REDACTED]`. If a real secret ever shows anyway, rotate it first, then fix.
- **Stop forecasting now**: `kill_switch.py halt --scope forecasting --reason "..."` (scoring goes on)
  or `--scope global` (everything stops except recording missed days and alerting).
- **Stop the schedules**: `forecast_schedules_live = false`; plan, apply.
- **New image**: build (step 3), put the new digest in tfvars, plan, apply, then the access check (step 6).
  **The next rebuild also carries the audit-head change (F03, owner 2026-12-23; NOT YET APPLIED):**
  governance loses its write access to audit-head. Never apply that change on its own: the image
  running now still expects the access, so `forecast-check-access` would show a known FAIL.
  - Build from a commit that contains the change, and set the new digest before planning.
  - Expect 0 to add, **5 to change** (4 jobs, the audit-head policy), 0 to destroy, plus only what
    else that release announces. A plan with the policy but not the 4 jobs: stop, do not apply.
  - Until then every plan from a branch with this change shows the policy as 1 to change. Apply
    anything else (such as F60) from a commit without it.
  - After the apply, all four access checks must say PASS on every line. Rolling back to an older
    image brings the known govern FAIL back; the daily jobs do not use audit-head.
- **Roll back**: the previous digest in tfvars; plan, apply. Never clear the digest: that plans to
  delete the jobs, and deletion protection stops it halfway.
- **Hard stops** (each stops before a forecast is locked, emails, and is the reason of the missed entry):
  `wrong_feed` or `incomplete_data` (`bad_snapshot`, `bad_data` emails), `settings_mismatch`,
  `out_of_range`, `rejected`, `chain_broken`. The reason waits in `state/<day>/stopped.json`. With a broken
  chain nothing can be entered: repair it first, and the next govern run records the miss.
  A sealed snapshot is never replaced; if one is bad, ingest stops too (next entry).
- **Bad sealed snapshot** (`bad_snapshot` on its own day, then `ingest_stuck` every day it lasts, weekends
  included). An unreadable manifest shows as `job_failed` naming it, until a newer calendar is stored.
  Nothing new is sealed and each session is a missed one until you act. Never overwrite or delete the
  snapshot, its files or its manifest.
  1. Note the session and the reason in the email: `feed is ...`, `... is missing or changed`, or
     `manifest ... is invalid`. A changed file means somebody or something wrote to a create-only bucket:
     look at who may write there before going on.
     `gcloud storage ls -L gs://$P-kestrel-forward/snapshots/<day>.json` shows when it was created.
  2. Halt if you do not know the cause: `kill_switch.py halt --scope forecasting --reason "..."`.
  3. Add the session to `config/governance/bad_snapshots.json`, commit, and get CI green:
     `{"session": "<day>", "reason": "...", "approved_by": "adam", "approved_on": "<today>"}`
  4. Build and deploy that commit (docs/deploy-audit-fixes.md, one image), not from 13:00 to 17:59 New York.
  5. The next ingest starts from the newest snapshot not listed and downloads the missing days again. Check
     that a new `snapshots/<today>.json` exists, that no `ingest_stuck` email came, and resume the switch.
  6. The lost days stay missed. Their sessions are still scored for forecasts made earlier.
- **The govern log line**: `pass complete: accepted N, rejected N, missed N, scored N, chain ok`.
  `idle, chain not read` is normal outside the window. Every rejection is a WARNING with its reason, and
  each pass with one also sends a `forecast_rejected` alert with all of them and fails, so a second email
  policy sees it. The alert policy emails on `kestrel_alert`, never on severity, and sends at most one
  email per 5 minutes: with several alerts at once, read the log or `scripts.ledger_check` for the rest.
- **Settings mismatch**: a setting in code or config differs from the reviewed
  `config/governance/forecast_settings.json`. Find out which change did it. Edit the file only as an
  owner decision, in the same commit as that change.
- **Image order**: deploy B1, then B2 (docs/DECISIONS.md, 2026-12-24). After B2 has run, roll back to B1
  at most: older images cannot read its records and would call the ledger broken. Change images only
  outside the window from the close to 60 minutes after it, so no forecast is waiting in the queue.
- **Look at the ledger yourself**: `uv run python -m scripts.ledger_check` (`--day YYYY-MM-DD` for another
  session). Read-only, your own login. Prints chain status, entry count, accepted, missed and rejected
  with the reason; never values or scores.
- **Checkpoint missing after a crash** (F47; every govern run fails): `forecast-verify` prints the
  sequence number and hash. Check that entry, then
  `run govern scripts.governance_job,forecast-repair,--seq,N,--hash,H`. It can only add the one
  missing checkpoint. Any other state is refused: stop and investigate.
- **Missed days** are recorded and emailed, never backfilled. A `calendar_late` email means that
  day's calendar never arrived; the missed entry follows once a newer one does.
- **Void days** (the exchange unexpectedly did not open): written by governance alone, on the next
  open day, with a `void` email. There is no manual void command. Forecasts for that day stay in the
  ledger, unscored; the scoreboard and digest show the count.
- **Risk: whoever can change the govern job controls the ledger.** Its image and environment change
  only through your apply. CI never deploys; never grant run.developer, run.admin or Editor.
