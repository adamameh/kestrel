# Deploy the audit fixes (owner runs every command)

Two images, in this order: **B1** (commit `23364e5`), then the **head** of `audit-fixes`. Both before
**13:00 New York on 2026-12-29**.

**Rules**
- **No apply from 13:00 to 17:59 New York**, on any day. The jobs run then.
- If a plan shows other counts than written here, stop and do not apply.
- `infra/` is the same in both commits, so every plan runs from the head checkout. Only the digest changes.
- Do not open `scoreboard/` files written before the head image has run a full day.
- Nothing here was tested on Google Cloud. The plan counts come from reading the Terraform code.

```sh
cd /Users/adam/kestrel && git switch audit-fixes && git status --short   # must print nothing
P=kestrel-agent-518402 R=us-central1
V=/Users/adam/kestrel/infra/terraform.tfvars
B1=$(git rev-parse 23364e5) HEAD_C=$(git rev-parse audit-fixes)
export KESTREL_MODE=paper KESTREL_GCP_PROJECT_ID=$P
run() { gcloud run jobs execute kestrel-forecast-$1 --project=$P --region=$R --wait --args="$2"; }
build() { C=$1; D=$(mktemp -d)
  git archive --format=tar.gz -o $D/src.tgz $C
  tar -xzf $D/src.tgz -C $D infra/image/cloudbuild.yaml
  gcloud builds submit $D/src.tgz --project=$P --config=$D/infra/image/cloudbuild.yaml \
    --substitutions=_COMMIT=$C --gcs-source-staging-dir=gs://$P-kestrel-build-source/source
  gcloud artifacts docker images describe $R-docker.pkg.dev/$P/kestrel-jobs/forecast:$C \
    --format='value(image_summary.digest)'; }
plan() { terraform -chdir=infra plan -no-color -var-file=$V -out=tfplan | tee infra/tfplan.txt; }
```

## 1. Push and CI
Push B1 alone first. A second push cancels a CI run that is still going, so wait for each.
```sh
git push origin $B1:refs/heads/audit-fixes      # wait: python, secrets and terraform all green
git push origin audit-fixes                     # the head; wait for green again
```
- This also puts `docs/FORECAST_RULES.md` on GitHub before the first score. It must be there before the
  close on Dec 29 even if the deploy slips.
- Branch CI runs the fast tests. The full suite runs on `main`: if you merge, use a **merge commit, not a
  squash**, so that `23364e5` keeps its hash.

## 2. B1
1. **Note the way back**: the digest now in the tfvars file. By STATUS.md it is
   `sha256:f0a661705a489ccb9fdcf45802d90c895e05765a85b8d17a3989c515476348da`.
2. **Build**: `build $B1`. Write down the digest it prints.
3. **Plan**: set `forecast_image_digest` in the tfvars file to that digest, then `plan`.
   Expect **0 to add, 5 to change, 0 to destroy**: the 4 jobs, and the audit-head bucket policy (governance
   loses its write access, F03, waiting since Dec 23). The policy without the 4 jobs: stop.
4. **Apply**: `terraform -chdir=infra apply tfplan`. Then `plan` again: it must say "No changes".

**Checks after B1** (all before going on)
```sh
run ingest   scripts.forecast_cloud,check-access,--job,ingest
run forecast scripts.forecast_cloud,check-access,--job,forecast
run digest   scripts.forecast_cloud,check-access,--job,digest
run govern   scripts.governance_job,forecast-check-access
run govern   scripts.governance_job,forecast-verify
gcloud logging read 'resource.type="cloud_run_job" AND (jsonPayload.kestrel_event="access" OR jsonPayload.kestrel_event="verify" OR jsonPayload.kestrel_alert:*)' \
  --project=$P --freshness=30m --limit=300 --format='value(jsonPayload.kestrel_alert,jsonPayload.message)'
uv run python -m scripts.ledger_check
```
- Every access line says PASS, for govern too.
- Verify says `ok`, and entries equals the checkpoint. `ledger_check` says `LEDGER CHAIN OK` and
  `AUDIT CHAIN OK`, with the same number of entries.
- No alert lines. If one of these fails, roll back (section 4) and do not go on to the head.

## 3. The head
1. **Build**: `build $HEAD_C`. Write down the digest. Keep B1's: it is the way back.
2. **Plan**: put the new digest in the tfvars file, then `plan`.
   Expect **0 to add, 4 to change, 0 to destroy**: the 4 jobs, image only.
3. **Apply** as before, then a second `plan` must say "No changes".

**Checks after the head, still before 13:00**: the same block as after B1, and
```sh
run forecast scripts.forecast_cloud,forecast,--no-publish
```
It must succeed without a `job_failed` email. It compares the image's settings with the reviewed file and,
before the close, does nothing else. A `SettingsMismatch` means the image must not stay: roll back to B1.

**Checks on the first afternoon** (times for a 16:00 close)
```sh
gcloud logging read 'resource.type="cloud_run_job" AND (jsonPayload.kestrel_event="govern_ran" OR jsonPayload.kestrel_alert:*)' \
  --project=$P --freshness=5h --limit=100 --format='value(timestamp,jsonPayload.kestrel_alert,jsonPayload.message)'
```
- After 16:23: a line `pass complete: ... chain ok`. On Dec 29 one session (the 28th) gets scored.
- After 16:33: `accepted 2` (base_rate and coin_flip; the others wait for 20 or 22 sessions).
- After 17:03: `missed 0`, and later lines say `idle, chain not read`.
- After 18:00: `uv run python -m scripts.ledger_check` shows 2 ACCEPTED for the day and the chain OK.
- The scoreboard is score-free. This prints 1 without showing the file (use the day it ran):
  ```sh
  gcloud storage cat gs://$P-kestrel-forward/scoreboard/2026-12-29.json | grep -c '"scores": "hidden"'
  ```

## 4. Rollback (not from 13:00 to 17:59 either)
Put the older digest in the tfvars file, `plan`, expect **0 to add, 4 to change, 0 to destroy**, apply, run
the checks after B1. Never clear the digest: that plans to delete the jobs.
- **Head to B1**: always allowed. B1 reads everything the head wrote. It shows running scores again: keep
  Slack paused and do not open `scoreboard/`.
- **B1 to the image from step 2.1**: allowed only if the head never recorded a forecast. After that the old
  image calls the ledger broken and the snapshots unreadable. Its govern access check shows the known FAIL
  on audit-head; the daily jobs do not use it.
- **Problem during the window**: do not apply. Run
  `uv run python scripts/kill_switch.py halt --scope forecasting --reason "..."` and roll back after 18:00.

## 5. Slack digest (after 18:00 on the head's first full day)
1. **Dry run**: `run digest scripts.forecast_cloud,digest,--dry-run-post`. It posts one message marked
   `[DRY RUN]`. It must show counts, "Scores are shown only at checkpoints", and no Brier, QLIKE or hit rate.
   If the log says "may show running scores: not posted", the scoreboard is from an older image: wait for
   the head's first full day.
2. **Turn it on** if you approve that post: `forecast_digest_live = true` in the tfvars file, then `plan`.
   Expect **0 to add, 1 to change, 0 to destroy**: the digest schedule, paused to running. Apply after 18:00.
3. **Check**: `gcloud scheduler jobs list --location=$R --project=$P --format='table(name.basename(),state)'`
   shows all four ENABLED. The first real post comes after the next session's lock, at about 17:09.
4. **Turn it off**: `forecast_digest_live = false`, `plan` (1 to change), apply.
   **If you ever roll back to B1, turn it off first**: B1's digest would post running scores.
