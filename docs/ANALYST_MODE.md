# Analyst mode (Phase 5A): design only, no code yet

Goal: measure whether an LLM analyst forecasts better than chance on forward, point-in-time
data. Null hypothesis: it does not. CLAUDE.md hard rules apply throughout.

## Placement
- An Analyst sub-team inside Research, on the existing agent runtime: permissions, per-agent
  budgets, kill switches, audit log. No new runtime.
- LLM calls go through the Claude API; the key lives in Secret Manager (name only in config).
- **Before any real LLM call, show the owner an estimated daily LLM cost** and wait for OK.

## Forecast record (typed, schema-validated)
- Fields: symbol, direction, horizon, probability, rationale, sources, inputs hash.
- Plus analyst id (variant), and a submission time stamped by governance, not the analyst.
- Point-in-time inputs only. News and other external text are untrusted data (rule 13).
- Invalid output is refused and recorded; no retry that could shop for an answer.

## Ledger
- Submitted over Pub/Sub into an append-only, governance-owned forecast ledger BEFORE the
  outcome is known. A forecast received at or after its horizon starts is rejected.
- Analysts can publish only; they cannot read back, edit or delete (rule 12).

## Scorer (deterministic, no LLM)
- Resolves each forecast after its horizon from lake data; sessions from the calendar.
- Reports Brier score, log loss, calibration, hit rate vs base rate, and the same for
  baselines: always-up, momentum, coin flip.
- Missing or stale data leaves a forecast unresolved and counted; it is never dropped.
- Forward-only. LLM forecasts are never backtested (the model may remember the outcome).

## Variants and proof
- Any change to prompt, model or inputs is a new analyst with a fresh record.
- Every analyst variant counts as a trial in the multiple-testing correction, including
  abandoned ones.
- "Proven" requires owner-set thresholds in config/governance. There are no defaults:
  a missing threshold means never proven.

## Use of forecasts
- Proven forecasts may be used as filters in strategy specs (5B); those strategies go
  straight to paper shadow, ALERT_ONLY (see Open questions).
- Analysts never reach the order path (rule 4).

## Slack
- ANALYST alerts are labelled "forecast, not a trade" and carry the analyst's track record.
- A daily scoreboard digest. Unresolved or uncomputed values show "n/a".

## Roadmap
After 5A works end to end on the current 4 symbols, expand toward ~25-27 diverse symbols,
keeping 3-5 of Alpaca's 30 live slots spare. Each new symbol needs: history download,
quality report, calendar check, and an owner-approved risk-bucket assignment.

## Open questions (owner, before 5B builds filters)
1. A forecast used as a strategy filter is LLM output that changes which orders the
   executor places. Rule 4 says no LLM output may reach the order path. Owner, 2026-12-22: filtered
   strategies stay ALERT_ONLY (no orders); decide before 5B; leaning: keep rule 4 strict.
2. "Straight to paper shadow" skips the Phase 4 gates, since LLM filters cannot be
   backtested. Phase 8 says the executor runs only gate-passed strategies. Which applies,
   and what forward evidence replaces the gates?
3. Where the forecast counts as a trial: its own counter, or the trial registry's global N.
