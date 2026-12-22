# Status (2026-12-22)

## Current phase
4E, governance on IAM. Steps 0-6 done 2026-12-22. **Steps 7-9 (research lake read + wall
test) are scheduled after 2026-12-29**, once soft-deleted holdout objects expire.
Trading is paper only. Nothing is deployed and nothing trades.

## Done
- 0 scaffold, CI, secret scanning, paper mode assertion
- 1 kestrel_core; 2 orchestrator and agent runtime
- 3 SIP research lake (QQQ, TLT, GLD, XLE), Firestore stores, GCS audit log
- 4-ALERTS display-only Slack alerts (not deployed)
- 4A backtester; 4B trials, DSR, holdout; 4C robustness; 4D promotion gates
- 4E ledgers and holdout behind IAM (steps 0-6)

## Next
4E steps 7-9, then:
- 5A.2 ledger, scorer, price-only baselines (no LLM), can start now,
  [ANALYST_MODE.md](ANALYST_MODE.md); forward forecasts need a current-data path
- 5A.1 macro data in parallel once terms confirmed, [DATA_SOURCES.md](DATA_SOURCES.md)
- 5A.3 LLM analysts (after baselines run; owner approves cost)
- 5B literature scout, strategy researcher, red team; backlog [HYPOTHESES.md](HYPOTHESES.md)

## Data constraints
- Alpaca free plan: live websocket limited to 30 symbols, real-time is IEX only.
  Historical SIP is unaffected.
- Revisit Algo Trader Plus only when a candidate enters paper shadow or the universe
  exceeds ~25 symbols.

## Open follow-ups (full text in [DECISIONS.md](DECISIONS.md))
- **4E:** F01 real-write IAM test; F02 JIT-grant exposure; F03 audit-head append-only;
  F04 steps 7-9.
- **5A:** F05 real LLM client and real cost; F06 per-agent SA at runtime; F07 persist run
  state; F08 tamper-proof budgets; F41 publisher terms (5A.1); F42 licensed IV source.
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
- **Unscheduled:** F36 holdout batch builder (don't `download` into data/lake); F37
  FakeDocStore vs real locks; F38 sell fee; F39 CODEOWNERS; F40 in-process seal bypass.

## Where things live
- Rules and phases: `CLAUDE.md`. Design: `docs/ARCHITECTURE.md`. Operations:
  `docs/RUNBOOK.md`. Decisions: `docs/DECISIONS.md` (old ones in `decisions_archive.md`).
  IBKR contract (no code): `docs/BROKER_IBKR.md`.
- Code: `packages/kestrel_{core,agents,gcp,alerts,lake,validation}`, `services/`,
  `scripts/`, `infra/`. Owner-set thresholds: `config/governance/`.
- Tests: `uv run pytest -m "not slow" -q` (under a minute); full suite about 14 minutes.
