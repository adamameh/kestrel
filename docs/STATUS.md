# Status (2026-12-22)

## Current phase
4E, governance on IAM. Steps 0-6 done 2026-12-22. **Steps 7-9 (research lake read + wall
test) are scheduled after 2026-12-29**, once soft-deleted holdout objects expire.
**5A.2** forecasting core: code done on branch `phase-5a2-forecasting`, waiting for the owner to
run the ladder on real data. Trading is paper only. Nothing is deployed and nothing trades.

## Done
- 0 scaffold, CI, secret scanning, paper mode assertion
- 1 kestrel_core; 2 orchestrator and agent runtime
- 3 SIP research lake (QQQ, TLT, GLD, XLE), Firestore stores, GCS audit log
- 4-ALERTS display-only Slack alerts (not deployed)
- 4A backtester; 4B trials, DSR, holdout; 4C robustness; 4D promotion gates
- 4E ledgers and holdout behind IAM (steps 0-6)
- 5A.2 `kestrel_models`, ladder, forecast ledger, scorer, local daily job, digest, spec indicators

## Next
4E steps 7-9, then:
- 5A.2 ([ANALYST_MODE.md](ANALYST_MODE.md)): owner runs ladder, freeze, init, daily rehearsal
  (RUNBOOK); then the Cloud Run step (F43) starts the official ledger
- 5A.1 macro data in parallel once terms confirmed, [DATA_SOURCES.md](DATA_SOURCES.md)
- 5A.3 LLM analysts (after baselines run; owner approves cost)
- 5B literature scout, strategy researcher, red team; backlog [HYPOTHESES.md](HYPOTHESES.md)

## 5A.2: tested, not tested, risks
- Tested offline: point-in-time inputs, lock edges, tampering, known answers, and the whole job
  against a fake Alpaca.
- The first real ladder run crashed in EGARCH; fixed on synthetic data, the real cause is unknown
  until the owner runs `ladder_diagnose` (F50 if it is a data fault).
- NOT tested: a complete ladder on real data, a real same-day download, Pub/Sub transport for
  forecasts, anything on Cloud Run.
- Risks: band and vol forecasts start around late January 2027; the forward test finds only
  large edges (next table). "Not proven" at day 250 does not mean "no edge".

### What the forward test can detect
Smallest true improvement found 80% of the time (`python -m kestrel_validation.forecast_power`).
Alpha is split over the registered trials: 6 = the four references only (best case), 27 =
every ladder model registered as well.

| Trials | Days | Alpha per test | Hit rate | Brier gain | QLIKE gain |
|---|---|---|---|---|---|
| 6 | 60 | 0.00083 | 73.7% to 86.6% | 0.056 to 0.134 | 0.115 (41%) |
| 6 | 120 | 0.00250 | 66.0% to 78.0% | 0.026 to 0.079 | 0.072 (26%) |
| 6 | 250 | 0.00500 | 60.6% to 70.0% | 0.011 to 0.040 | 0.047 (17%) |
| 27 | 60 | 0.00019 | 75.7% to 88.4% | 0.066 to 0.148 | 0.128 (46%) |
| 27 | 120 | 0.00056 | 67.9% to 80.4% | 0.032 to 0.093 | 0.082 (29%) |
| 27 | 250 | 0.00111 | 62.1% to 72.3% | 0.015 to 0.050 | 0.053 (19%) |

- Hit rate and Brier: against the coin flip. The low end assumes the four symbols are
  independent bets, the high end that they all move together; the truth is in between.
- QLIKE: against the rolling std, share of its loss in brackets. The day-to-day noise comes
  from simulated GARCH data, so treat it as approximate.

## Data constraints
- Alpaca free plan: live websocket limited to 30 symbols, real-time is IEX only.
  Historical SIP is unaffected.
- Revisit Algo Trader Plus only when a candidate enters paper shadow or the universe
  exceeds ~25 symbols.

## Open follow-ups (full text in [DECISIONS.md](DECISIONS.md))
- **4E:** F01 real-write IAM test; F02 JIT-grant exposure; F03 audit-head append-only;
  F04 steps 7-9.
- **5A:** F05 real LLM client and real cost; F06 per-agent SA at runtime; F07 persist run
  state; F08 tamper-proof budgets; F41 publisher terms (5A.1); F42 licensed IV source; F43
  Cloud Run forecast job; F44 first real same-day pull; F47 ledger repair command.
- **5B:** F09 research submits via Pub/Sub; F10 PBO replay cache; F11 forecast filters vs
  rule 4 (owner decision).
- **6/7:** F12 approver identity; F13 approval view; F14 alerts audit grant; F15 where the
  alert builder runs; F16 gate evidence hashes.
- **8:** F17 session filter; F18-F20 kill switches, atomic RiskBook, gap risk and breaker;
  F21 Firestore PITR; F22 provider pin; F23-F27 broker adapter, position reads, alert
  dedupe, earnings source, position cap; F28-F30 SignalEngine parity, flatten alarm,
  corporate actions before open; F31-F32 owner-only approvals, run-config hash and
  revoke-flatten; F33 no revoke/enable command.
- **9/11:** F34 actual print time for TCA; F35 commissions.
- **Unscheduled:** F37
  FakeDocStore vs real locks; F38 sell fee; F39 CODEOWNERS; F40 in-process seal bypass.

## Where things live
- Rules and phases: `CLAUDE.md`. Design: `docs/ARCHITECTURE.md`. Operations:
  `docs/RUNBOOK.md`. Decisions: `docs/DECISIONS.md` (old ones in `decisions_archive.md`).
  IBKR contract (no code): `docs/BROKER_IBKR.md`.
- Code: `packages/kestrel_{core,agents,gcp,alerts,lake,models,validation}`, `services/`,
  `scripts/`, `infra/`. Owner-set thresholds: `config/governance/`.
- Tests: `uv run pytest -m "not slow" -q` (under a minute); full suite about 14 minutes.
