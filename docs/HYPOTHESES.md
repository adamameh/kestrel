# Hypothesis backlog (design only; nothing here has been tested)

Every entry is assumed false. A test starts only after its family and hypothesis are
registered; every variant is a trial. All tests respect the sealed holdout (2025-06-18).

## H-001 Expected-range fade ("IV walls")
- Source: social media claim. Untrusted; a tournament result, n=1.
- Rationale: variance risk premium (implied vol tends to exceed realized) and
  dealer-hedging mean reversion.
- Test (a): % of days QQQ closes within ±1σ and ±1.65σ of a point-in-time expected range.
  Compare with the normal-distribution rates (68%, 90%); calibration alone is not an edge.
- Test (b): fade the first intraday touch of the band, stop beyond it, target VWAP or
  midpoint, net of 2x costs.
- Test (b), band-edge variant (external idea, unverified; added 2026-12-22): fade when price
  touches the ±1.65σ band intraday. This is test (b) at the outer band, not a new family; the
  ±1σ and ±1.65σ versions are separate trials, and so is each side.
- v1: realized-vol range from the lake. v2: daily VXN (VIX) as implied vol, prior day's
  close, scaled to one day (/ sqrt(252)). **v2 is blocked until a licensed implied-vol source
  exists** (Cboe terms; DATA_SOURCES.md).
- To fix before any test (each choice is a trial): band centre (proposed: prior close).
- Also a 5A forecast: "closes inside band, p" (5A.2 `h001_band`: 20-session band around the
  prior close).
- In the spec schema since 5A.2: `expected_range_upper/lower` (realized vol, prior close).
- Still missing: the implied-vol range from VXN; first-touch state; stop relative to the band (only ATR
  or percent stops exist); target at VWAP or midpoint (only R-multiple targets; a VWAP
  exit can use `vwap_dist`). One spec has one direction, so each side is its own spec.

## Literature-sourced hypotheses
- A 5B literature scout reads papers (arXiv q-fin, SSRN, journals) as untrusted data and
  turns each into a written hypothesis plus typed spec. It never uses the paper's code.
- Record: citation, first public date, journal publication date, claimed result.
- Each paper is its own hypothesis family.
- The harness reports in-sample and POST-PUBLICATION separately; post-publication is the
  primary evidence. (Proposed boundary: journal publication date.)
- Prioritise time-series and intraday papers. Cross-sectional and fundamentals papers are
  out of scope until universe Stage 1 ([ARCHITECTURE.md](ARCHITECTURE.md#universe-expansion-staged)).
- Sources, and which may be read by a program: [DATA_SOURCES.md](DATA_SOURCES.md#literature-5b-scout).
- Forums, Reddit and Medium are leads only, never evidence.
- Store the citation, date, claimed result and our own summary. Never a copy of the paper.
- Flag scope mismatch: many results are for futures or stock factors, not our four ETFs.

## Seeds
### H-002 Time-series momentum
- Moskowitz, Ooi, Pedersen, "Time series momentum", JFE 104(2):228-250, 2012.
- Claim: an instrument's own past return predicts its next return, across 58 futures and
  forwards (12-month lookback; from memory, check against the paper).
- Missing: daily and monthly bars; long return lookbacks (periods cap at 390 bars);
  overnight and multi-day holding (specs are intraday only); volatility scaling of size.

### H-003 Intraday momentum
- Gao, Han, Li, Zhou, "Market intraday momentum", JFE 129(2):394-414, 2018.
- Claim: the first half-hour return, measured from the previous close, predicts the last
  half-hour return (S&P 500 ETF, 1993-2013; also other ETFs).
- Missing: a return from the previous close to a fixed minute, held for later bars.
  `minutes_since_open` and `minutes_to_close` already give the entry and exit times.

### H-004 Volatility-managed exposure
- Moreira, Muir, "Volatility-Managed Portfolios", Journal of Finance 72(4):1611-1644, 2017.
- Claim: scaling exposure by the inverse of last month's realized variance raises
  risk-adjusted return. Counter-evidence: Cederburg et al. (2020) find no systematic
  out-of-sample gain.
- Missing: a realized-variance indicator over past sessions; size as a function of an
  indicator (`risk_fraction` is constant); overnight holding; monthly rebalancing.

## External ideas (added 2026-12-22)
Source of H-005 to H-007: external idea, unverified. No number or citation below has been
checked. Each needs a written rationale (who is on the other side) before any test, and every
variant is a trial.

### H-005 Monday intraday drift
- Claim: long QQQ from Monday open to Monday close beats the other weekdays.
- Search problem: Monday was picked from a scan of weekdays, so all five weekdays count as
  trials, not one. Conditional splits (e.g. only after a red Friday) are extra trials.
- Counter-evidence: the classic weekend effect decayed after publication.
- Our sealed holdout (2025-06-18 to 2026-12-18) overlaps the claimed period, so a holdout pass
  would not be independent evidence. Forward data is the real test.
- Missing: a weekday condition in the spec schema; a written rationale.

### H-006 Forced flows (family)
- Rationale: some traders must trade at a known time whatever the price.
- Members, each at least one trial:
  - (a) leveraged-ETF rebalancing into the close;
  - (b) turn of the month;
  - (c) month-end and quarter-end stock-bond rebalancing (QQQ against TLT);
  - (d) index rebalance days.
- Missing: calendar conditions (month end, quarter end, rebalance dates from a point-in-time
  source); a two-leg spec for (c); overnight holding for (b) and probably (c), since specs are
  intraday only; the day's return so far for (a).

### H-007 Opening range breakout on QQQ
- Zarattini & Aziz (2023), SSRN 4416622; 5-minute opening range. SSRN is manual-read only.
- Primary evidence: performance after April 2023. Outside the holdout that is only about 26
  months (to 2025-06-17).
- Counter-evidence (unverified): replications report that it works gross, is about zero net of
  costs, and failed one out-of-sample test. Judge it net, at 2x costs.
- Variants: range of 5, 15 or 30 minutes; mechanical fade (break, then a close back inside the
  range); value-area break (low priority; needs volume by price, so it is a volume signal and
  falls under proposal P05 in [DECISIONS.md](DECISIONS.md)).
- Missing: opening-range high and low indicators; first-break state; stop at the range edge.
