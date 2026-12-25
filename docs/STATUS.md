# Status (2026-12-24)

## Current phase
4E, governance on IAM. Steps 0-6 done 2026-12-22. **Steps 7-9 (research lake read + wall
test) are scheduled after 2026-12-29**, once soft-deleted holdout objects expire.
**5A.2** forecasting core: branch `phase-5a2-forecasting`; ladder run and forecasters
frozen by the owner 2026-12-22; local rehearsal passed 2026-12-23 (not counted).
**5A.2b** official jobs on Cloud Run: branch `phase-5a2b-official`, **live since 2026-12-23
19:10 New York**; Slack digest still paused; live state below. Trading is paper only; nothing trades.

## Audit fixes (branch `audit-fixes`, 2026-12-24; NOT merged, NOT deployed)
Findings and decisions: [audit-2026-12-24.md](audit-2026-12-24.md). Rules: [FORECAST_RULES.md](FORECAST_RULES.md).
- **Built**: rules F and G; frozen-output test; research diagnostics; named feed; hashed settings (B1, then
  B2); hard stops with reasons and alerts; hidden scores; `scripts/ledger_check.py`; trial drafts
  ([drafts](drafts/forecast-trials-2026-12.md)). The frozen forecasters' outputs and hashes are unchanged.
- **Tested** with made-up data: every hard stop, Dec 24 to Dec 29 across B1 and B2 and back, and today's
  deployed code (`7facca6`) and B1's own code (`23364e5`) reading the records they must be able to read.
- **Not tested**: anything on Google Cloud, the real ledger, real bars. The full diagnostics run on
  the research lake has not been made, so the bias, the decay limits and the FAIL line have no numbers yet.
- **Not built**: the holdout path and the governance check of the decay limits.
- **Risks**: until the new image runs, the deployed one writes running scores to `scoreboard/` from
  2026-12-29. After B2 has run, never go back past B1. A bad sealed snapshot also stops later ingests.
- **Added after the owner's review**: every rejection emails; a bad sealed snapshot alerts daily and can be
  skipped by an owner list; diagnostics refuse sealed days and report power at the live checkpoints.
- **Next (owner)**: [deploy-audit-fixes.md](deploy-audit-fixes.md), B1 then the branch head, both before
  13:00 New York on 2026-12-29; run `uv run python -m kestrel_validation.loss_diagnostics`.

## 5A.2b live state (2026-12-23, reported by the owner)
- Apply 1 done (30 added) and apply 2 done (12 added); 0 changed, 0 destroyed in both.
- Image `sha256:f0a661705a489ccb9fdcf45802d90c895e05765a85b8d17a3989c515476348da`, built from
  commit `9f9cc32` as `kst-build`. All 4 jobs run on this digest.
- Schedulers: ingest, forecast and govern ENABLED, digest PAUSED.
- Default-account roles removed (`roles/editor`, `roles/cloudbuild.builds.builder`); check 1 clean
  after apply 2.
- Scheduler retry drift fixed (`e96fb37`); a fresh plan shows "No changes".
- **Part A done 2026-12-23.** Step 5: all 6 kill switches read "running" (`forecasting` created).
  Step 6: ingest, forecast, digest and govern each 28/28 checks as expected, no FAIL.
- F01 stays open: it is about kst-orchestrator, which step 6 does not test. For the four forecast
  accounts, real Firestore requests now prove they read `kestrel-control` and cannot write it.
- **Rehearsal passed 2026-12-23**, 16:21 New York (local, main checkout, exit 0): base_rate and
  coin_flip issued; the first real same-day pull worked (F44 closed).
- **Smoke test passed 2026-12-23** (Part B step 7, before 17:00): cloud ingest OK; with `forecasting`
  halted the forecast job sent nothing ("forecasting is halted"); govern failed with
  `not_initialised` as intended and the alert email arrived. All 6 switches are back to running.
- **Go-live done 2026-12-23, 19:10 New York.** Step 8: `forecast-init` recorded 4 ladder runs and
  6 forecasters (14 trials); `forecast-verify` ok (10 entries, chain and checkpoint agree).
  Step 9: apply 0 added, 4 changed, 0 destroyed. F43 closed.
- **Next:** check the first scheduled runs on 2026-12-24. Step 10 (Slack digest) is pending until a
  scoreboard exists and the owner approves the dry-run post.
- The owner runs every cloud command. Work in the worktree `.claude/worktrees/5a2b`; 5A.2b was
  merged to main at `f1f9e19` (2026-12-23).

## Done
- 0 scaffold, CI, secret scanning, paper mode assertion
- 1 kestrel_core; 2 orchestrator and agent runtime
- 3 SIP research lake (QQQ, TLT, GLD, XLE), Firestore stores, GCS audit log
- 4-ALERTS display-only Slack alerts (not deployed)
- 4A backtester; 4B trials, DSR, holdout; 4C robustness; 4D promotion gates
- 4E ledgers and holdout behind IAM (steps 0-6)
- 5A.2 `kestrel_models`, ladder, forecast ledger, scorer, local daily job, digest, spec indicators
- 5A.2b official forecast jobs on Cloud Run, live (Slack digest pending)

## Next
4E steps 7-9, then:
- 5A.2b: watch the first scheduled runs, then RUNBOOK step 10 (Slack digest)
- 5A.1 macro data in parallel once terms confirmed, [DATA_SOURCES.md](DATA_SOURCES.md)
- 5A.3 LLM analysts (after baselines run; owner approves cost); "why it moved" explainer;
  news sentiment later
- Diagnostics phase (F56): P01-P06 built as reports, none a gate ([DECISIONS.md](DECISIONS.md)); P04 and
  P06 ran on real pre-holdout data 2026-12-23; P01-P03 and P05 run with the first real trial. P06 stays off the forward lane (owner; revisit late January 2027). P07 comes with universe Stage 1
- **5B blockers**: F60 DONE 2026-12-23 (alert applied, live test passed). F03 copy done 2026-12-23
  (nothing to copy), governance's audit-head write access is removed in code, applied only
  with the next forecast image (RUNBOOK)
- 5B prerequisites: F08 tamper-proof budgets, F57 coordinator's own service account
- 5B research memory first, then literature scout, strategy researcher, red team, research
  coordinator; backlog [HYPOTHESES.md](HYPOTHESES.md) (H-001 to H-007, none tested as a strategy)

Later (design only, [ARCHITECTURE.md](ARCHITECTURE.md#planned-additions-2026-12-22-design-only)):
- Combiner: once forecasters have forward records
- 6: per-symbol page and read-only "ask about Kestrel" chat
- 8: min-variance or risk-parity weights; sizing to a p95 drawdown limit
- Universe: Stage 1 all US stocks and ETFs, daily bars (blocked: F52); Stage 2 intraday subset
  with paid data; Stage 3 options (blocked: licensed data)
- 12: public news and analysis site, after Kestrel is complete
- Parked: business setup (DECISIONS.md)

## 5A.2: tested, not tested, risks
- Tested offline: point-in-time inputs, lock edges, tampering, known answers, and the whole job
  against a fake Alpaca.
- Ladder result (reports 20261223T024138Z, pre-holdout data): har_rv_log won volatility, QLIKE
  0.335 against EWMA 0.380 (t = 4.96). **Designed after seeing results; the forward lane is its
  real test.** base_rate won direction, barely: Brier 0.24894 against 0.25 for the coin flip.
  Not registered: momentum, GARCH, GJR, EGARCH, the old HAR-RV.
- Frozen in `config/forecasters/`: 6 forecasters, 14 forecast trials (version x target): coin_flip 1,
  base_rate 1, rolling_std 2, h001_band 2, ewma 4, har_rv_log 4.
- Tested for real: the same-day download, in the 2026-12-23 rehearsal (F44), on one regular session.
- Risks: band and vol forecasts start around late January 2027; the forward test finds only
  large edges (next table). "Not proven" at day 250 does not mean "no edge".

## 5A.2b: tested, not tested, risks
- Tested offline with fakes: every job end to end, void and missed days, overlapping runs, a kill
  before each write, lock edges, halts, tampered files, ledger repair, exact IAM guards. The
  owner's `terraform plan` of 2026-12-23 shows 30 to add, 0 to change, 0 to destroy.
- Tested in the cloud (owner, 2026-12-23): `check-access` as each of the 4 accounts, 28/28. Real
  requests: creates in the forward bucket, Firestore reads and denied writes. Permission queries
  only: Pub/Sub, secrets, the other buckets, changing the govern job.
- Smoke test (owner, 2026-12-23): the real ingest, the forecasting halt, and one alert email
  (`not_initialised`).
- Go-live (owner, 2026-12-23): ledger and checkpoint writes in the cloud (`forecast-init`, 10 entries).
- NOT tested: publish, drain, scoring and Slack post in the cloud; a scheduler starting a job;
  the other email alerts.
- Risks: a corrupted stored snapshot stops later ingests until fixed by hand (F58); the
  secret filter cannot see native code that writes to the output directly; a crash inside a ledger append closes the ledger
  until the owner repairs it; each run re-reads the whole ledger, slower as it grows.

### What the forward test can detect
Smallest true improvement found 80% of the time (`python -m kestrel_validation.forecast_power`).
Alpha is split over the registered trials: 6 = the four references only (best case), 31 =
every ladder model registered as well. 14 are registered, so the real figures lie between
the two (alpha per test 0.00036, 0.00107 and 0.00214).

| Trials | Days | Alpha per test | Hit rate | Brier gain | QLIKE gain |
|---|---|---|---|---|---|
| 6 | 60 | 0.00083 | 73.7% to 86.6% | 0.056 to 0.134 | 0.115 (41%) |
| 6 | 120 | 0.00250 | 66.0% to 78.0% | 0.026 to 0.079 | 0.072 (26%) |
| 6 | 250 | 0.00500 | 60.6% to 70.0% | 0.011 to 0.040 | 0.047 (17%) |
| 31 | 60 | 0.00016 | 75.9% to 88.6% | 0.067 to 0.149 | 0.130 (46%) |
| 31 | 120 | 0.00048 | 68.0% to 80.6% | 0.033 to 0.094 | 0.083 (30%) |
| 31 | 250 | 0.00097 | 62.2% to 72.5% | 0.015 to 0.051 | 0.054 (19%) |

- Hit rate and Brier: against the coin flip. The low end assumes the four symbols are
  independent bets, the high end that they all move together; the truth is in between.
- QLIKE: against the rolling std, share of its loss in brackets. The day-to-day noise comes
  from simulated GARCH data, so treat it as approximate.

## Data constraints
- Alpaca free plan: live websocket limited to 30 symbols, real-time is IEX only.
  Historical SIP is unaffected.
- Revisit Algo Trader Plus only when a candidate enters paper shadow or universe Stage 2
  (live intraday subset) starts. Stage 1 uses the historical API, which has no 30-symbol cap.

## Open follow-ups (full text in [DECISIONS.md](DECISIONS.md))
- **4E:** F01 real-write IAM test (kst-orchestrator); F02 JIT-grant exposure; F03 create-only heads (built, copy done; audit-head grant removal goes out with the next forecast image; blocks 5B);
  F04 steps 7-9.
- **5A:** F05 real LLM client and real cost; F06 per-agent SA at runtime; F07 persist run
  state; F08 tamper-proof budgets; F41 publisher terms (5A.1); F42 licensed IV source; F53 news API terms;
  F58 corrupted snapshot.
- **CI:** F61 full suite in parallel on main and nightly, target under 8 minutes (not started).
- **5B:** F09 research submits via Pub/Sub; F10 PBO replay cache; F11 forecast filters vs
  rule 4 (owner decision); F54 research memory design; F56 diagnostics
  P01-P06; F57 coordinator account.
- **6/7:** F12 approver identity; F13 approval view; F14 alerts audit grant; F15 where the
  alert builder runs; F16 gate evidence hashes.
- **8:** F17 session filter; F18-F20 kill switches, atomic RiskBook, gap risk and breaker;
  F21 Firestore PITR; F22 provider pin; F23-F27 broker adapter, position reads, alert
  dedupe, earnings source, position cap; F28-F30 SignalEngine parity, flatten alarm,
  corporate actions before open; F31-F32 owner-only approvals, run-config hash and
  revoke-flatten; F33 no revoke/enable command.
- **9/11:** F34 actual print time for TCA; F35 commissions.
- **Universe / 12:** F52 point-in-time universe with delisted symbols (blocker); F55 public site
  terms and costs.
- **Unscheduled:** F37
  FakeDocStore vs real locks; F38 sell fee; F39 CODEOWNERS; F40 in-process seal bypass.

## Where things live
- Rules and phases: `CLAUDE.md`. Design: `docs/ARCHITECTURE.md`. Operations:
  `docs/RUNBOOK.md`. Decisions: `docs/DECISIONS.md` (old ones in `decisions_archive.md`).
  IBKR contract (no code): `docs/BROKER_IBKR.md`.
- Code: `packages/kestrel_{core,agents,gcp,alerts,lake,models,validation}`, `services/`,
  `scripts/`, `infra/`. Owner-set thresholds: `config/governance/`.
- Tests: `uv run pytest -m "not slow" -q` (about 3 minutes in one process; CI runs it as two);
  full suite about 20 minutes, on main, nightly and before each commit.
