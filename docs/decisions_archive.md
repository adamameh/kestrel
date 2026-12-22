# Decisions archive

Original entries, verbatim, removed from DECISIONS.md on 2026-12-22. Not in force
unless DECISIONS.md says so.

## Done (21)

- [Done, Phase 3C] Firestore KillSwitchStore, BudgetStore (transactional) and ApprovalStore exist (packages/kestrel_gcp). Agent run state is still in memory (see follow-up below).
- [Done, Phase 3C] Forced-interleaving tests (fake before_commit barrier) for budget reserve/settle/release and approval consume (tests/gcp/test_firestore_stores.py).
- [Done, Phase 3C] Audit sink: GCS, one create-only object per entry, 90-day retention (unlocked), head checkpoint in a governance-only bucket (kestrel_gcp/audit_gcs.py).
- [Done, Phase 3C, owner runs] scripts/seed_kill_switches.py seeds explicit false flags (create-only); RUNBOOK updated.
- [Done, Phase 2] `kestrel_core/types.py` and `calendar.py` shadowed stdlib modules; renamed to domain_types.py and market_calendar.py.
- [Done, Phase 3B] Alpaca calendar verified: real 2026 snapshot (tests/fixtures/alpaca_calendar_2026.json, 251 sessions) equals the Phase 1 test fixture exactly (10 holidays, early closes Nov 27 and Dec 24); the fixture was missing 7 holidays and now lists all 10 (tests/core/test_calendar.py).
- [Done, Phase 3B] Calendar response format confirmed: the real 2026 response parsed with the strict parser (date, "HH:MM" open/close).
- [Done, Phase 3B] Corporate actions present after the full download: TLT 130 monthly, QQQ 45 and XLE 43 quarterly dividends, XLE 2-for-1 split 2025-12-05 (adjusted close continuous). Whether start/end filter on ex_date or process_date is still not known; the year-by-year query over the whole range covers both.
- [Done, Phase 4A] TLT and GLD are thin at 1-minute: 5m bars come from kestrel_core.bars.resample (no new download), and the stale/thin fill rules are in the backtester cost model.
- [Done, Phase 3B] The 663 closed-day bars were Sunday overnight-session trades on 2026-12-06 (331) and 2026-12-13 (332), 21:00-23:59 ET; correctly dropped. Re-run report clean.
- [Done, Phase 4A] Dividend adjustment: point-in-time, in kestrel_core.adjust (signals only; fills use raw prices).
- [Done, Phase 3C] FallbackAuditLog writes failures to a local JSONL and stderr, then raises AuditUnavailable; flatten/risk-reducing guards still pass.
- [Done, Phase 3C] Resume claims the run under a lock (second resume gets RunError) and consume is one transaction on the approval doc carrying the run id (tests/agents/test_concurrent_resume.py).
- [Done, Phase 3B] The data-only Alpaca account can still place paper orders with its keys; ingest uses only a GET-only market-data client (tests/ingest/test_ingest_isolation.py).
- [Done, Phase 4A] Owner approved config/backtest_costs.json as proposed (approved_by adam, 2026-12-21).
- [Done, Phase 4A] Checked in the lake: Alpaca does NOT restate pre-split dividends. XLE (2-for-1 on 2025-12-05) paid 0.70-0.75 per quarter from 2024-06 to 2025-09, against raw prior closes near 84-93 (about 0.8%). From 2025-12-22 it paid 0.37-0.39 against closes near 44-64. So cash is on the ex-date share basis, as adjust.py assumes. This is Alpaca's response as downloaded after the split. Stock dividends and spin-offs are still not ingested.
- [Done, Phase 4A] risk_cap_exceeded_on_fill test added. The symbol-ordering test was confirmed red on the old per-symbol loop (GLD entry rejected), then green with the fix restored.
- [Done, Phase 4A] Test-writer pass: 22 edge-case tests (tests/backtester/test_edge_cases.py) found no bugs.
- [Done, Phase 4C] Weekly trial cap: enforced (see the 2026-12-21 Phase 4C entries).
- [Done, Phase 4D] Null drop rate above a threshold (set in 4D) = CANNOT EVALUATE: the candidate is never passed on that run; a None drop rate (null section failed) is treated the same. Threshold 0.05 (gates.json).
- [Done, Phase 4D] Robustness results are reported only. 4D must set thresholds on the null p-value, unmatched nulls, cliffs, bootstrap drawdown, regime and cost-stress results, and decide whether unmatched nulls block promotion. All are gates now (see the Phase 4D entries); unmatched nulls block through the drop-rate gate.

## Closed by later work (12)

- [Phase 3B, needs owner apply] Research-lake bucket lifecycle rule (noncurrent versions deleted after 30 days) is in infra/main.tf; apply before the first sync.
  - Closed 2026-12-22: lifecycle rule confirmed live on the bucket (read-only describe, 2026-12-22).
- [Phase 4-ALERTS follow-up, needs owner apply] svc-alerts + kestrel-slack-alerts-webhook slot are in infra/main.tf; owner runs plan/apply and adds the webhook value.
  - Closed 2026-12-22: webhook stored and [TEST] alert delivered 2026-12-21 (RUNBOOK, owner report).
- [Phase 4B follow-up, before Phase 5, owner] Put the holdout in a separate bucket readable only by the promotion SA (IAM wall; the code seal stays as defense in depth).
  - Closed 2026-12-22: holdout bucket and kst-promotion reader built and applied (Phase 4E steps 0-6).
- [Phase 4B follow-up, before Phase 5, owner] Move the trial registry from local JSONL to a governance-owned GCS store (append-only, research SA write-only via an API, external head anchor).
  - Closed 2026-12-22: trial registry on the governance GCS store (config/governance/stores.json).
- [Phase 4C known limit] No CLI subcommand for run_robustness yet (Python API only); add one with the Research Team in Phase 5. Real-data runs were out of scope: nothing was run on lake data.
  - Closed 2026-12-22: governance drain runs the full robustness suite (4E).
- [Phase 4D finding, needs owner decision] DSR uses the cross-trial variance of Sharpes, and the 14 perturbation variants count as full trials (4C owner). When a real edge's neighbours share it, they widen that variance and raise the expected-max benchmark. Measured: with 90 sessions the planted edge reached only DSR 0.61-0.92 across four noise/drift settings, and the low-noise world 0.04 (benchmark 3.4 against Sharpe 2.92). With 179 sessions it passes at 0.958. On real data this may reject genuine edges whose neighbours are also good. Options: count perturbation variants in N but leave them out of the variance, or cluster near-duplicate trials. Not changed.
  - Closed 2026-12-22: resolved by DSR clusters (4D owner decisions, round 2).
- [Phase 4D known limit] Rule 12 is enforced in code (guards, fixed paths), not IAM: in-process code could still write data/gates/ directly. The governance GCS store and separate SA before Phase 5 cover the gate ledger as well as the trial registry.
  - Closed 2026-12-22: gate ledger on the governance store with its own SA (4E).
- [Phase 5 follow-up] Research may not import kestrel_validation.promotion (4B guard kept). Phase 5 needs a request path for evaluations (e.g. a queue the governance job drains) and an owner-approved guard revision.
  - Closed 2026-12-22: submission path and guard revisions built (4E).
- [Phase 4D known limit] Null, bootstrap and regime summaries are still trusted as recorded (protected by the guard only, not recomputed); recompute from the recorded seeds, or move the writer behind the governance service account, before Phase 5 research agents run.
  - Closed 2026-12-22: gate job recomputes null, bootstrap and regime evidence (4E).
- [Phase 4D known limit] Research picks the family, so PBO can be run on a small family while exploration happens in another (global DSR still counts it). Option for the owner: a minimum number of independently proposed (non-variant) specs in the PBO set.
  - Closed 2026-12-22: owner adopted pbo_min_proposed (4).
- [Pre-Phase-5 required, owner] Null, bootstrap and regime results are recomputed by the gate job (from the recorded seeds and the replayed candidate), not trusted as recorded.
  - Closed 2026-12-22: done in 4E (recompute.py).
- [Phase 4E follow-up, owner] A gcs-mode gate-job entry point (script calling evaluate_candidate) needs a revision of the 4D guard that bars scripts from it.
  - Closed 2026-12-22: scripts/governance_job.py evaluate exists.

## Merged or reworded into open items (5)

- [Phase 3C, unverified] IAM Condition expression format for Firestore databases (`resource.name == "projects/P/databases/D"`) was not confirmed from Google docs (fetch blocked). Verify with Policy Troubleshooter or an impersonated write before relying on it.
  - Closed 2026-12-22: merged into the impersonated-write item.
- [Phase 8 prerequisite] The alerts layer compares the run_config_hash the caller claims; sizing uses SizingPolicy and live equity, not the validated config. Phase 8: the executor computes the hash itself from what it sizes with, takes risk fraction from the spec and enforces max leverage; owner to decide what "equity" means in the binding (validated starting equity vs live). Revocation must also trigger a flatten.
  - Closed 2026-12-22: merged into the run_config_hash item.
- [Phase 4E follow-up] New data after the split: holdout bucket objects cannot be overwritten (retention), so later holdout downloads need new object names and per-batch manifests; ingest sync-command now refuses any lake with post-holdout rows.
  - Closed 2026-12-22: batches done (4E); remaining builder tool kept as its own item.
- [Phase 5] Research CLI/run_trial still use governance_registry(); with the gcs config they now refuse. Phase 5 wires them to publish submissions as the research SA.
  - Closed 2026-12-22: kept as the Phase 5B submit-CLI item.
- [Phase 4E, OPEN] While a JIT grant is open, owner ADC can impersonate kst-governance / kst-promotion: build-time agents running with owner ADC could act as them; deny rules cover gcloud holdout reads but not Python clients. Research lake noncurrent versions: RUNBOOK order + bucket-wide verify_upload are the only controls before the lake flip. Builder for holdout batch N from fresh ingest: not written. Phase 5 research CLI must publish submissions (no local backtests).
  - Closed 2026-12-22: split into the JIT-grant risk, batch-builder and submit-CLI items.

## Superseded or historical (14)

- 2026-12-20 Phase 0: No GCP project yet; all cloud commands live in RUNBOOK "Later: when I have a GCP project".
- 2026-12-20 Phase 2: Run state is in memory and a run must be driven by one caller at a time; persistent, concurrency-safe run state moves with the Firestore stores to Phase 3.
- 2026-12-20 Phase 3B: With TLT (monthly) and XLE in the universe, dividends are a material share of return, and the lake only split-adjusts. Total-return research needs the dividend adjustment (follow-up moved up to Phase 4 start).
- 2026-12-20 Phase 3B: 663 bars on calendar-closed days were dropped, all in 2026 chunks (none in 2016-2025). Timezone bug ruled out (all kept bars 09:30-15:59 ET every year, DST correct). The manifest now records date, count, volume and ET time range per closed day; the 2026 re-run will identify them.
- 2026-12-21 Phase 4-ALERTS: Built before the Phase 4 harness, against fixture signals only (owner). New package kestrel_alerts; no LLM, no order path (static tests).
- 2026-12-22 Phase 3C: Policy Troubleshooter (owner ran): orchestrator storage.objects.delete on audit-log bucket = NOT_GRANTED (only objectCreator/objectViewer there; no deny policies exist). Firestore checks returned INVALID_RESOURCE_NAME: the troubleshooter does not support named Firestore databases.
- 2026-12-22 Phase 3C: Static project-IAM check (owner): orchestrator holds only datastore.user conditioned to kestrel-runtime and datastore.viewer conditioned to kestrel-control; no unconditioned grants. Condition format is still unproven by a real request (see open follow-up).
- 2026-12-21 Phase 4B: holdout enforced in code only: sealed lake readers/views (bars by trading date, sessions, corporate actions by ex_date), run_trial rejects bars in the holdout, and static guards. Only kestrel_validation.promotion may issue a grant; ingest uses kestrel_lake.ingest_access (unsealed). In-process code that opens Parquet directly bypasses the seal; guards forbid that in research/backtester/validation.
- 2026-12-21 Phase 4B: measured power on synthetic data (reported, not tuned): DSR detects a true per-session Sharpe of 0.25 among 20 trials (T=500) 94% of the time and 0.30 every time in 100 seeds. Walk-forward alone detects 0.30 among 12 in 91% of seeds.
- 2026-12-21 Phase 4B: every ledger append writes its resulting head to the audit log under the same store lock, and verify()/append check the ledger head against that anchor. This catches tail truncation, but rewriting BOTH local files consistently is still possible until the GCS move. If the audit write fails after a ledger write, every later append/verify fails closed until a human looks.
- 2026-12-21 Phase 4C: measured on synthetic data (seed 11, 60 sessions, 20 nulls), not tuned. Planted 20-30 drift: Sharpe 3.67 against null p95 1.17 (p = 1/21, the minimum); worst perturbation loss 15%, not fragile. Fragile one-bar drift: 7.91 against 1.11, entry +1 bar loses 101%: fragile. Noise: p = 0.33, and at most 1 of 6 noise seeds reaches the minimum p.
- 2026-12-21 Phase 4C review fix: the guard's name collector did not see keyword arguments (f(entry_override=...) passed the guard). It now collects keyword and parameter names; a probe file was shown to fail both override guards.
- 2026-12-21 Phase 4C: measured distance of the pruned null sampler from uniform (tests/validation/test_null_uniformity.py, fake engine, all feasible K-sets enumerated, N = 20000). Case 1 (3 days x 4 bars, K = 2, 1 entry a day): TVD 0.062 against a uniform-sampling noise floor of 0.015, drop 0. Case 2 (2 days x 5 bars, K = 3, 2 a day, 1-bar hold): TVD 0.076 against 0.017, drop 0.0008. Cause: on a collision the engine keeps the EARLIER draw, so early bars are slightly favoured. The bias is real but small; the test pins it below 0.09 / 0.11 and above twice the noise.
- [Phase 4D known limit] The known-answer tests take about 3-4 minutes (real engine, 5 worlds).

## Historical RUNBOOK sections (removed 2026-12-22, verbatim)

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
