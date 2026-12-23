# Kestrel architecture

Detail moved out of CLAUDE.md (2026-12-22), verbatim. The 13 hard rules stay in
CLAUDE.md and override anything here. Requirements below are still binding.
Phase 5 is now split into 5A ([ANALYST_MODE.md](ANALYST_MODE.md)) and 5B.

## Overview

A multi-team agent infrastructure on Google Cloud (us-central1). Teams of AI agents do
research, build and maintain the dashboard, scout opportunities, and support a
deterministic trading system. Trading starts in PAPER mode (Alpaca paper API); real
money is unlocked only through Phase 11. Capital preservation, safety, and honest
measurement matter more than features or speed.

## Agent infrastructure (company layer)
- An Orchestrator coordinates Teams: Research, Web/Dashboard, Trading, Opportunities.
  Each team has a lead agent and sub-agents, defined in config with: role, allowed
  tools, own service account, daily budget, and approval requirements.
- Least privilege: each agent gets only the tools and permissions its role needs.
- Hard per-agent caps on LLM spend, tool calls, and actions per day, enforced in code
  (not in prompts).
- Append-only audit log of every agent action: agent, action, inputs, outcome, cost,
  timestamp. Agents can write to it but not edit or delete it.
- Human approval queue for gated actions, with a clear record of who approved what.
- Kill switches: one global, one per team. Tested regularly.
- Two kinds of agents; do not confuse them:
  - BUILD-TIME: Claude Code subagents in .claude/agents/ that help write this repo.
  - RUNTIME: agents that run on the infrastructure. These need the controls above.

## Teams
- Research Team: generates trading-strategy candidates, runs them through the
  validation harness, writes reports. Also does market and event research for ops.
- Web/Dashboard Team: builds and maintains the Command Center UI. Can change UI code
  through pull requests only; deploys require my approval.
- Trading Team: the deterministic executor plus monitoring/reporting agents (risk
  monitor, reconciliation, TCA reporter). Agents may monitor, explain, and alert.
  Only the executor places orders, inside hard limits coded in it.
- Opportunities Team: SCOUT MODE ONLY until I say otherwise. Finds and scores
  opportunities online and reports: source, expected income, effort, legal/ToS risk,
  red flags. It takes no actions, signs up for nothing, spends nothing, contacts no
  one. Assume most "make money online" opportunities are scams or violate platform
  terms; skepticism is the default.

## Strategy Research (no strategy is pre-chosen)
- All previous strategies are scrapped. Research agents generate candidates; none are
  trusted.
- Every candidate needs a written economic hypothesis (who is on the other side and
  why the edge should persist) BEFORE any test. No hypothesis, no test.
- Candidates are typed, schema-validated JSON specs, never free-form code.
- Every attempt, pass or fail, is written to the trial registry. The trial count
  feeds the Deflated Sharpe calculation. Hard cap on trials per week.
- Validation harness: purged/embargoed walk-forward, CPCV and PBO, Deflated Sharpe,
  block-bootstrap Monte Carlo, random-entry null strategies, cost stress at 1x/2x/3x,
  parameter perturbation, regime slices.
- Sealed holdout (last 12-24 months) readable only by the promotion job, once per
  candidate. Prefer forward paper data collected after today as the ultimate test.
- Promotion gates are code, not judgment: DSR threshold, PBO limit, positive at 2x
  cost, minimum independent trades, MC drawdown bound, year-by-year stability, low
  correlation to existing book. Then 60-90 days of paper shadow with measured
  slippage (decision, arrival, fill price). Agents recommend; gates and I decide.
- Most ideas should be rejected. A pipeline that passes many candidates is suspect.
- The validation harness and trial registry MUST exist before any research agent may
  generate candidates.
- Research data: consolidated (SIP) 1m/5m bars from 2016+ in Parquet on GCS, queried
  with DuckDB. Alpaca's IEX feed covers only a small share of volume; document which
  feed any live signal depends on.

## Trading execution design (deterministic, applies to the executor)
- Risk-based sizing with a portfolio-level risk budget. Correlated instruments share a
  risk bucket with a combined open-risk cap.
- Server-side bracket/OCO stops. Daily drawdown breaker measured on equity including
  unrealized P&L, persisted in Firestore.
- Mandatory end-of-day flatten (if the strategy is intraday) with TWO independent
  triggers, plus an alarm if any position is open after the flatten window.
- Reconcile with the broker every few minutes (broker is source of truth). Idempotent
  orders via `client_order_id`. Log the full order lifecycle.
- Do not hardcode day-trading rules (PDT was replaced by intraday margin standards in
  2026). Make them a broker-config constraint.
- Every result and ledger record is stamped with git SHA, config hash, and data hash.
- Replay-parity test: the live decision function run over historical bars must match
  the backtester's decisions.

## Ops and Command Center
- Market-hours-aware health invariants: data freshness, row counts increasing, every
  position has a live stop, no positions after flatten, breaker state, agent budget
  usage, agent error rates. Alerts via Cloud Monitoring to a channel I choose.
- UI shows "n/a" for anything not actually computed. Never show placeholder
  confidences or fake data.
- NEVER deploy unauthenticated; use IAP or Cloud Run IAM from the first deploy. The UI
  service holds no trading keys; account data comes from a separate private service.
  Render all external text with textContent, validate URL schemes, use
  rel="noopener noreferrer". Don't expose raw logs; filter and sanitize. Action
  buttons require authenticated, rate-limited calls.

## Stack
Python 3.12, uv, pydantic, pytest, ruff, mypy. FastAPI. Terraform for infra.
GCP: Cloud Run (services and jobs), Scheduler, Pub/Sub, BigQuery, Firestore, GCS,
Secret Manager, Cloud Monitoring. One least-privilege service account per service
and per agent team.

## Repo layout
/packages/kestrel_core (types, calendar, sizing, risk, audit log, agent registry)
/packages/kestrel_agents (orchestrator, team and agent framework, approval queue)
/services/{ingest,executor,research,backtester,ops,command_center}
/.claude/agents (build-time Claude Code subagents)
/infra (Terraform) /docs (DECISIONS.md, RUNBOOK.md) /tests

## Original phase list (current list: CLAUDE.md)
0. Repo scaffold, CI, secret scanning, config with mode assertion (paper), Terraform
   skeleton (no apply), starter build-time subagents in .claude/agents/
1. kestrel_core: types, market calendar service, sizing and risk-bucket logic,
   kill switches, audit log, agent registry, permission model, budgets, approval
   queue. Heavy unit tests.
2. Orchestrator and agent runtime: team/agent framework, tool allowlists, per-agent
   service accounts, budget enforcement, audit logging. Tested with dummy agents.
3. Data: ingest to Pub/Sub and BigQuery with freshness checks, zero-volume and stale
   bar handling; research lake downloader (SIP, 2016+).
4. Validation harness: backtester with cost model and fill rules, lookahead tests,
   strategy spec schema, walk-forward, CPCV, DSR plus trial registry, Monte Carlo,
   null tests, sealed holdout, promotion gates. (Split into sub-prompts.)
5. Research Team: hypothesis, spec, harness pipeline with trial caps and reports.
6. Command Center behind IAP (read-only views first) and the Web/Dashboard Team via
   pull requests.
7. Ops watchdog with real invariants and alerting.
8. Executor in PAPER: brackets, reconciliation, breaker, double flatten, replay-parity
   test; Trading Team monitoring agents. Only runs strategies that passed Phase 4 gates.
9. TCA and the paper shadow-period dashboard.
10. Opportunities Team in scout mode only.
11. LIVE TRADING (locked; only after I say "start Phase 11"). All of the following:
   - Strategy passed Phase 4 gates AND 60-90 days of paper shadow, with measured
     slippage within cost assumptions.
   - Separate live API keys under different secret names and a separate service
     account. Paper and live never share credentials.
   - Live requires TWO independent switches: an environment setting plus a Firestore
     flag I set by hand. Either missing means paper only.
   - Hard limits enforced in code, not config: max capital deployed, max position size,
     max daily loss, max orders per day. Defaults start tiny; raising them needs my
     approval.
   - Starts with an amount I'm fully prepared to lose, and the kill switch is tested
     BEFORE funding.
   - Every live order is logged and mirrored to an alert channel I can see.

## Planned additions (2026-12-22, design only)
Added after the move from CLAUDE.md; nothing here is built. Ideas come from outside sources
and are unverified. Hard limits for everything below: it cannot modify gates, holdout, budgets
or permissions (rule 12); it never reaches the order path (rule 4); external text is untrusted
until verified (rule 13).

### Research memory (5B, needed from day one of the research team)
- Governance-owned, append-only knowledge base of every hypothesis, trial, result (failures
  included), literature claim, data fault, exclusion and decision.
- Agents read it and submit entries. They never edit or delete.
- It is the source of truth for trial counting, so a dead idea cannot be retested under a new
  name. To avoid two counts, it should index the existing trial registry and forecast ledger,
  not copy them (confirm in the 5B design).
- Literature claims stay "pending" until the citation and numbers are verified, then are
  promoted to trusted knowledge (idea from FounderOS's promotion-gated memory; unverified).

### Research coordinator (5B, own service account)
- Reads the memory and proposes the next experiments within the trial budget. Proposals only;
  the harness and the owner decide.
- Runs as its own service account, not kst-orchestrator (owner, 2026-12-22), with no write
  access to budgets, gates, holdout, registry or permissions. Prerequisites for 5B: F57, F08.

### Combiner (later, once forecasters have forward records)
- Signal-stacking of proven forecasts only. Combining weights are fitted, so they count as
  trials, on top of the trials of the forecasts combined.
- Any use in trading stays subject to the rule 4 decision (F11).

### Command Center views (Phase 6)
- Per-symbol page, read-only: chart, current forecasts, each forecaster's ledger record,
  timestamped news links, data-quality flags.
- "Ask about Kestrel" chat, read-only, over the ledger and scoreboard. No access to orders or
  settings. It makes LLM calls, so it needs a cost estimate and a budget cap.

### Risk and sizing (Phase 8)
- Portfolio weights: minimum variance or risk parity with shrunk covariance (Ledoit-Wolf), not
  classic mean-variance, which depends on noisy expected returns.
- Size positions so the block-bootstrapped p95 drawdown stays within the owner-set limit.
- Both live in the shared sizing module (rule 5) and are validated before use.

### Universe expansion (staged)
Replaces the earlier ~25-27 symbol target. The 30-symbol cap applies to streaming only.
- **Stage 1: daily-bar forecasting across all US stocks and ETFs**, via the historical API.
  - Blocker: a point-in-time universe including delisted symbols (survivorship bias). No source yet.
  - Corporate actions at scale.
  - SEC EDGAR fundamentals, point in time by filing date (terms check first), with automated
    statement-analysis features.
  - Daily bars for all; minute bars only for an active subset.
  - Heavy compute moves to the cloud later, with owner budget approval.
  - Scoring: cross-sectional IC and rank-IC (P07). Breadth, the number of independent
    forecasts, is the main lever for detecting and using small edges. Stocks move together,
    so 5,000 symbols are far fewer than 5,000 independent forecasts.
- **Stage 2: intraday active subset** with paid live data (cost approval, rule 11).
- **Stage 3: options.** A separate phase with its own cost, risk and paper rules. Blocked
  until licensed options data exists.

### Phase 12: public site (after Kestrel is complete)
- Daily market news and analysis: links and our own summaries only, no buy or sell advice, and
  a "not investment advice" notice.
- Every post goes through the human approval queue (rule 11).
- Blockers: news terms; Alpaca data redistribution terms; advice rules in Canada if monetized;
  hosting and domain cost approval.
