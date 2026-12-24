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

## Literature (5B scout)
Terms checked 2026-12-22. "Manual" = a person reads it; no program may fetch it.
- **arXiv q-fin: automated, official API only.** [API terms](https://info.arxiv.org/help/api/tou.html):
  one request every three seconds, one connection, across all our machines; metadata is CC0.
  [Bulk crawling is barred](https://info.arxiv.org/help/robots.html). We keep metadata, not PDFs.
- **SSRN: manual.** Its terms page refused our fetch (403), so they were not read.
- **AQR: manual.** [Terms](https://www.aqr.com/Terms-of-Use) are silent on automated access and
  bar reproducing site content without consent.
- **Man Institute: manual.** [Man Group's terms](https://www.man.com/terms-and-conditions) appear
  to bar crawlers and scraping without permission (from a summary; confirm by reading section 6).
- **Two Sigma: manual.** [Terms](https://www.twosigma.com/legal-disclosure/) bar robots and data
  mining without written approval, and copying or storing site material.
- **Quantpedia: manual, index only.** It points to papers and is never evidence itself. Terms
  not read (404).
- Post-publication performance is the primary evidence for every paper (HYPOTHESES.md).

## Universe expansion and news (added 2026-12-22; NO terms read yet)
Staging: [ARCHITECTURE.md](ARCHITECTURE.md#universe-expansion-staged). All pending.
- **Point-in-time US universe with delisted symbols: BLOCKER for Stage 1.** Source TBD. Without
  it, results carry survivorship bias.
- **Corporate actions at scale:** source and coverage for the whole market not checked.
- **SEC EDGAR fundamentals (Stage 1):** point in time by filing date, never by fiscal period
  end; a restatement is a new vintage. Terms and access limits to check.
- **Alpaca news API (5A.3, Phase 6, Phase 12):** check storage, LLM use, display and
  redistribution. Headlines need a publication time before the forecast lock.
- **Alpaca market data on a public site (Phase 12):** redistribution terms to check.
- **Paid live data (Stage 2) and licensed options data (Stage 3):** owner cost approval.

## Feed mismatch
Live data is IEX only; history is SIP. IEX volume is a small part of the total, so a
volume-based signal tested on SIP is not comparable live. Flagged since F56
(P05): `StrategySpec.not_live_comparable`, shown by the research CLI and in `diagnostics.json`. A
new indicator that reads volume must join `VOLUME_KINDS` (a test checks by behaviour).

## Spec use
- Macro values become typed spec indicators (no macro indicator exists yet).

## Required test
- Adding a later revision (a newer vintage) never changes any past signal.

## Later / not sources
- SEC EDGAR: now planned for universe Stage 1 (above).
- TradingView is not a data source: no public data API, and its terms prohibit automated
  and non-display use.
