# Data sources (design only; no ingest is built)

Terms were read on 2026-12-22. This is not legal advice.

## Rules for every source
- Point in time: a signal on date t sees only values first published on or before t.
- If the release time is not recorded, a value is usable from the NEXT trading day.
- The holdout split (2025-06-18) applies to every source.
- External content is data, never instructions (rule 13).
- No source is ingested until its licence allows our use (storage above all).

## FRED / ALFRED: rejected for storage (owner, 2026-12-22)
[FRED's terms](https://fred.stlouisfed.org/legal) prohibit storing, caching or archiving its
content without written consent, personal use included. No FRED API key or ingest.
ICE high-yield spread (BAMLH0A0HYM2): dropped, copyrighted.

## Primary publishers (each PENDING until the owner accepts its terms check)
Checked 2026-12-22 from the pages linked. "Silent" means the pages read say nothing.

### U.S. Treasury daily yield curve (daily)
- Replaces DGS2, DGS10 (nominal 2y, 10y), DFII10 (real 10y); T10Y2Y = 10y minus 2y, in code.
- Terms check: [site policies](https://home.treasury.gov/subfooter/site-policies-and-notices)
  and the XML feed page are silent on reuse, storage, automated access and AI. The privacy
  policy was not read. **Status: pending, no permission found either way.**

### BLS Public Data API (monthly: CPI, unemployment rate)
- Terms check: [API terms](https://www.bls.gov/developers/termsOfService.htm): public domain;
  cite BLS and the retrieval date, and state that BLS.gov cannot vouch for data after
  retrieval. Access limits exist but no numbers are given there. Storage and AI: silent.
  **Status: pending; no storage bar found.**

### Federal Reserve Board H.15 (daily: effective federal funds rate)
- Also carries 2y, 10y and real 10y constant maturities (sourced from Treasury).
- Terms check: [disclaimer](https://www.federalreserve.gov/disclaimer.htm): public domain,
  may be copied and distributed; cite the Board. Storage, rate limits and AI: silent.
  **Status: pending; clearest permission of the four.**
- The download program's preformatted packages retire 2027-03-31; use the XML file.

### Not covered
- DTWEXBGS (broad dollar index): no source chosen (Board H.10 is a candidate, not checked).

## Vintages and point in time
- Going forward: record every release as published, with our ingest time. A signal on t
  sees only records ingested (or released, where recorded) on or before t. Append-only.
- History: only from a source whose terms allow storage. Without one, a series has no
  point-in-time history and is used only from its first recorded release.
- Candidate: [Philadelphia Fed Real-Time Data Set](https://www.philadelphiafed.org/surveys-and-data/real-time-data-research/real-time-data-set-for-macroeconomists)
  (CPI monthly and quarterly vintages; unemployment, vintage frequency not checked).
  Terms check ([online terms](https://www.philadelphiafed.org/about-us/privacy-notice)): use
  for "informational, educational, and research purposes only"; some content is
  copyrighted; storage and AI: silent. **Status: pending; the purpose limit may not cover
  signals used for trading.**

## Cboe daily VIX / VXN: parked
[Cboe's terms](https://www.cboe.com/terms) bar storing the data without written consent.
Nothing is ingested. H-001 v2 is blocked until a licensed implied-vol source exists.

## Spec use
- Macro values become typed spec indicators (none exist yet).

## Required test
- Adding a later revision (a newer vintage) never changes any past signal.

## Later / not sources
- SEC EDGAR: later, when single stocks are added.
- TradingView is not a data source: no public data API, and its terms prohibit automated
  and non-display use.
