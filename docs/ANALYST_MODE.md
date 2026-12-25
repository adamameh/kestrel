# Research team and analyst mode (Phase 5): 5A.2 built (rehearsal only), the rest is design

Goal: measure whether an LLM analyst forecasts better than chance on forward, point-in-time
data. Null hypothesis: it does not. CLAUDE.md hard rules apply throughout.

## Design principle
LLM agents only where judgment or reading is needed. Data ingest, statistical models and
scoring are deterministic code. Agents propose; governance tests and decides.

| Role | Kind | Phase | Does |
|---|---|---|---|
| Data steward | code | 5A.1 | ingest, point-in-time and quality checks |
| Quant baselines | code | 5A.2 | GARCH/HAR volatility, trend, macro regression forecasts |
| Scorer | code | 5A.2 | resolves and scores every forecast |
| Analyst forecasters | LLM | 5A.3 | forecasts |
| Literature scout | LLM | 5B | papers to hypotheses (HYPOTHESES.md) |
| Strategy researcher | LLM | 5B | hypotheses and specs |
| Red team | LLM | 5B | critiques a hypothesis before a trial is spent; no harness or gate access |

## Sub-phases
- 5A.2 forecasting core, can start now: ledger, scorer, price-only statistical baselines
  on existing lake data. No LLM. Real forward forecasts also need a current-data path
  (Open questions 3): the research lake stops before the holdout split.
- 5A.1 macro data foundation, in parallel, once publisher terms are confirmed
  ([DATA_SOURCES.md](DATA_SOURCES.md)). VIX is parked. Macro regression baselines wait for it.
- 5A.3 LLM analysts: only after the baselines run, and after the owner approves a cost
  estimate.

## Statistical baselines
- They submit to the same ledger, on the same events, and are scored by the same scorer.
- Every LLM analyst must beat them (and the simple baselines below) to count as proven.
- Fits use only data published at or before the forecast time.
- Built in 5A.2 (`kestrel_models`): coin flip, base rate, momentum; rolling std, EWMA, GARCH,
  GJR, EGARCH, HAR-RV; the H-001 v1 band. Parameters are frozen on pre-holdout data; a refit
  is a new version. Only references and ladder winners enter the forward ledger.
- Ladder pass: a lower mean QLIKE (vol) or Brier (direction) loss than the current best, and
  significant at 5%. Nested pairs must beat cutoffs calibrated by simulation to a false-pass rate of 5% or
  less (`config/governance/ladder_cutoffs.json`); no file, no pass.
- A model that fails is counted, never hidden: over 5% failed refits or 1% failed forecasts on
  any one symbol fails its ladder step.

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
- 5A.2 rule (owner): close-to-close targets, data cutoff = regular-session close, in the
  ledger by close + 60 minutes (early closes included). Governance rebuilds the inputs and
  compares hashes.
- **5A.3 needs a stricter rule.** News after the close leaks into an LLM's forecast of a
  close-to-close move, and an inputs hash cannot show what it read. Decide before 5A.3.
- Analysts can publish only; they cannot read back, edit or delete (rule 12).

## Scorer (deterministic, no LLM)
- Resolves each forecast after its horizon from lake data; sessions from the calendar.
- Reports Brier score, log loss, calibration, hit rate vs base rate, and the same for
  baselines: always-up, momentum, coin flip.
- Missing or stale data leaves a forecast unresolved and counted; it is never dropped.
- Outcomes are final once the NEXT session has closed (owner), so late bars and dividends are in.
- Exclusions (owner): only an objective data fault by the fixed rule in `session_fault`, approved
  in `config/governance/forecast_exclusions.json`, recorded before the session is scored.
  Excluded forecasts count as missing and stay in the ledger. The next session's return would
  start from the broken close, so it is lost too.
- No forecaster joins once forecasting has started, unless a new owner-approved alpha plan
  lists its exact version (owner).
- Forward-only. LLM forecasts are never backtested (the model may remember the outcome).
- Diagnostics ([DECISIONS.md](DECISIONS.md)): band hit rate on days when price touched the band,
  next to the overall rate (P06, built, pre-holdout data only); cross-sectional IC and rank-IC for
  multi-symbol return forecasts (P07, not built, with universe Stage 1).

### What the forward test can detect
Smallest true improvement found 80% of the time (`python -m kestrel_validation.forecast_power`).
Alpha is split over the registered trials: 6 = the four references only (best case), 31 =
every ladder model registered as well.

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

## 5A.3 additions (external ideas, unverified; design only)
- **"Why it moved" explainer.** Written from licensed news only, every claim cited, labelled
  "explanation, not forecast". Never scored and never an input to a forecast. Main use:
  post-mortems on forecast misses.
- **News sentiment, a later candidate signal.** Only headlines timestamped before the lock;
  only if the news source's terms allow storage (Alpaca news terms not yet checked,
  [DATA_SOURCES.md](DATA_SOURCES.md)). Each version is a trial and must pass the ladder.
  If an LLM scores the sentiment it cannot be backtested, so how it would pass a historical
  ladder is an open question. It also needs a new owner-approved alpha plan to join.

## Slack
- ANALYST alerts are labelled "forecast, not a trade" and carry the analyst's track record.
- A daily scoreboard digest. Unresolved or uncomputed values show "n/a".

## Roadmap
After 5A works end to end on the current 4 symbols, expand to the whole US market in stages
([ARCHITECTURE.md](ARCHITECTURE.md#universe-expansion-staged)); this replaces the earlier
~25-27 symbol target. Each new symbol still needs history, a quality report and a calendar
check (automated at scale), and an owner-approved risk bucket before it can be traded.
Adding symbols to the forward ledger adds tests, so it needs a new owner-approved alpha plan.

## Phase 5B rules (owner, 2026-12-24)
- Every AI idea and output is logged with the exact model version and its training cutoff.
- An AI idea counts only on data dated after that cutoff and after the idea was logged. Earlier results
  may be shown, labelled "possibly remembered", and are never evidence.
- Every trial is logged: rejected, abandoned and crashed ones too.
- An agent that reads the web gets no write access to the ledger, thresholds, scoring code or secrets,
  enforced by its service account, not by its prompt.
- Start with one agent plus a fixed checker (deterministic code, no LLM). A second agent needs a new
  owner decision.

## Open questions (owner, before 5B builds filters)
1. A forecast used as a strategy filter is LLM output that changes which orders the
   executor places. Rule 4 says no LLM output may reach the order path. Owner, 2026-12-22: filtered
   strategies stay ALERT_ONLY (no orders); decide before 5B; leaning: keep rule 4 strict.
2. "Straight to paper shadow" skips the Phase 4 gates, since LLM filters cannot be
   backtested. Phase 8 says the executor runs only gate-passed strategies. Which applies,
   and what forward evidence replaces the gates?
3. Decided 2026-12-22: the forward lane, `data/forward/` from 2026-12-21, for forecasting and
   scoring only (`config/governance/forward.json`).
4. Decided 2026-12-22: forecasts have their own trial counter. A strategy that uses a
   forecast brings that forecast's trial count with it (F11).
