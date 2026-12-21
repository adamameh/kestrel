# Decisions

One line per non-obvious decision. Newest last.

- 2026-12-20 Phase 0: uv workspace with src-layout members under packages/ and services/; root is a virtual (non-package) workspace.
- 2026-12-20 Phase 0: TradingMode enum has only PAPER; LIVE is not a value until Phase 11, so config cannot select live.
- 2026-12-20 Phase 0: Broker URL check is an allowlist (exact paper host, https, no port/creds/path), not a blocklist of live hosts.
- 2026-12-20 Phase 0: KESTREL_MODE=paper is required (no default); unset or any other value refuses to start. assert_mode_consistent runs inside Settings construction so an inconsistent Settings object cannot exist.
- 2026-12-20 Phase 0: Secret names must be lowercase kebab and contain "-paper-"; this also rejects pasted key material, which is upper/mixed case.
- 2026-12-20 Phase 0: pydantic hide_input_in_errors on all settings models so misplaced secrets never appear in error text.
- 2026-12-20 Phase 0: The live Alpaca host appears only in tests, as a rejection fixture; tests/test_no_live_paths.py fails if it appears in packages/services/infra/.github.
- 2026-12-20 Phase 0: Terraform uses an existing project (no billing access), region us-central1, GCS state via partial backend config; the state bucket is created by hand.
- 2026-12-20 Phase 0: Service accounts are created with zero IAM bindings; each binding lands in the phase that needs it. A separate "governance" SA owns evaluation systems (hard rule 12).
- 2026-12-20 Phase 0: Firestore delete protection on, deletion_policy ABANDON; PITR off for now (cost), revisit before Phase 8.
- 2026-12-20 Phase 0: Alert channel will be email (owner's choice); configured in Phase 7, not now.
- 2026-12-20 Phase 0: Only test-writer and secrets-auditor have Bash. Settings permission rules are session-wide, so per-subagent limits are enforced by a PreToolUse hook registered in .claude/settings.json (.claude/hooks/subagent_bash_guard.py) that keys on agent_type and fails closed; settings deny rules remain a session-wide backstop.
- 2026-12-20 Phase 0: Intended GitHub repo is private "kestrel"; owner creates it and pushes.
- 2026-12-20 Phase 0: No GCP project yet; all cloud commands live in RUNBOOK "Later: when I have a GCP project".
- 2026-12-20 Phase 1: Money, prices and caps are Decimal; floats are refused at module boundaries. Quantities are whole shares; sizing always rounds down.
- 2026-12-20 Phase 1: size_position refuses risk_fraction above 5% of equity (MAX_RISK_FRACTION, in code). It does not model gap risk; buckets and the breaker cover that.
- 2026-12-20 Phase 1: Risk-bucket caps are fractions of current equity (bucket and portfolio). A symbol with no bucket mapping is rejected, never given its own bucket.
- 2026-12-20 Phase 1: Calendar sources must declare the date range they cover; a covered date without a session is closed, and an uncovered date raises (fail closed). The flatten window is close minus a configurable lead (default 15 min) from the actual close, so it follows early closes.
- 2026-12-20 Phase 1: Kill switches fail closed (missing flag or store error = halted) but never block FLATTEN/REDUCE_RISK, even if the audit write fails. Order-path callers must use classify_order rather than self-declaring the kind.
- 2026-12-20 Phase 1: Budget day = local date at a configurable boundary (default 00:00 America/Toronto). Reservations settle against the day they were made. An overrun is recorded at its actual value and blocks further spend that day.
- 2026-12-20 Phase 1: Audit entries are SHA-256 hash-chained and secret-looking input keys are redacted. A chain alone cannot detect tail truncation or a full rewrite: a later phase must store the head hash outside the log (separate SA) or use locked storage (GCS bucket lock / BigQuery append-only with no delete IAM).
- 2026-12-20 Phase 1: Tools under the reserved prefix `orders.` cannot be put in any agent allowlist (hard rule 4). A service account may be shared by agents within one team but never across teams.
- 2026-12-20 Phase 1: Approval requests expire after 24h. Only HUMAN principals on the approver list may decide, and approver ids may not collide with agent ids. An approval is single-use (consume). Principal identity is caller-asserted until IAP lands in Phase 6.
- 2026-12-20 Phase 1: The approval queue model and in-memory implementation live in kestrel_core; runtime wiring goes in kestrel_agents (Phase 2).

## Follow-ups from Phase 1 (open; tagged with the phase that must fix them)

- [Phase 2] Firestore-backed KillSwitchStore, BudgetStore (transactional try_reserve) and approval queue store; none exist yet, only in-memory.
- [Phase 2] Concurrency test may not force a race under the GIL; add a forced-interleaving test against the transactional budget store.
- [Phase 2] Audit log storage: append-only sink (GCS bucket lock or BigQuery with no update/delete IAM) plus head hash stored outside the log under the governance SA; the in-memory log can be bypassed from inside Python.
- [Phase 2] Kill-switch flags fail closed when missing: seed an explicit `false` flag for global and every team at bootstrap, and document it in RUNBOOK.
- [Phase 2] `kestrel_core/types.py` and `calendar.py` shadow stdlib modules when run from inside the package folder; decide to rename or add a guard.
- [Phase 3] Alpaca calendar API CalendarSource (paper); verify holidays and early closes against real Alpaca data. Test fixtures were not checked against it.
- [Phase 6] Approver identity is caller-asserted; bind Principal to the IAP-authenticated identity.
- [Phase 8] Wire kill switches (via classify_order), sizing and RiskBook into the executor.
- [Phase 8] RiskBook check and set_open_risk are separate steps; make check-and-reserve atomic or enforce single-threaded use in the executor.
- [Phase 8] Sizing ignores stop gap-through risk; add gap-aware limits and the drawdown breaker in the executor (the Phase 4 backtester measures gap fills).
