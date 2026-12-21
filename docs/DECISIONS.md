# Decisions

One line per non-obvious decision. Newest last.

- 2026-12-20 Phase 0: uv workspace with src-layout members under packages/ and services/; root is a virtual (non-package) workspace.
- 2026-12-20 Phase 0: TradingMode enum has only PAPER; LIVE is not a value until Phase 11, so config cannot select live.
- 2026-12-20 Phase 0: Broker URL check is an allowlist (exact paper host, https, no port/creds/path), not a blocklist of live hosts.
- 2026-12-20 Phase 0: Settings default to paper; assert_mode_consistent runs inside Settings construction so an inconsistent Settings object cannot exist.
- 2026-12-20 Phase 0: Secret names must be lowercase kebab and contain "-paper-"; this also rejects pasted key material, which is upper/mixed case.
- 2026-12-20 Phase 0: pydantic hide_input_in_errors on all settings models so misplaced secrets never appear in error text.
- 2026-12-20 Phase 0: The live Alpaca host appears only in tests, as a rejection fixture; tests/test_no_live_paths.py fails if it appears in packages/services/infra/.github.
- 2026-12-20 Phase 0: Terraform uses an existing project (no billing access), region us-central1, GCS state via partial backend config; the state bucket is created by hand.
- 2026-12-20 Phase 0: Service accounts are created with zero IAM bindings; each binding lands in the phase that needs it. A separate "governance" SA owns evaluation systems (hard rule 12).
- 2026-12-20 Phase 0: Firestore delete protection on, deletion_policy ABANDON; PITR off for now (cost), revisit before Phase 8.
- 2026-12-20 Phase 0: Alert channel will be email (owner's choice); configured in Phase 7, not now.
- 2026-12-20 Phase 0: Subagent shell limits are stated in their prompts; .claude/settings.json deny rules add a coarse backstop for apply/destroy/secret access.
