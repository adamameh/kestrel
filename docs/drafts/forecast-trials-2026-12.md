# DRAFT: three possible forecaster trials (2026-12-24)

**Not registered, not run, no code.** Nothing here may enter the ladder, the ledger or `config/` before
the owner approves that trial by name. The frozen forecasters stay as they are: each draft would be a new
forecaster with its own name and version hash.

## What each one costs
| | Registered (live tests) | Tried on research data |
|---|---|---|
| Today | 14 | 35 |
| `ewma_rv` | +4 | +4 |
| `h001_wide` | +1 | +1 |
| `har_rv_log_neg` | +4 | +4 |
| **All three** | **23** | **44** |
| With the optional fourth | 27 | 48 |

- More registered trials make every live test stricter, also for the 14 already there (Holm).
- A trial counts from the moment it is run on research data, whether or not it is later registered.
- Every draft was thought of after seeing the research results, so a research win is weak evidence. The
  forward record decides.
- After the first live forecast a new forecaster needs a new owner-approved alpha plan
  (`added_versions`). It starts its own 60/120/250 day count and never shares days made before it existed.

## 1. `ewma_rv` (4 trials: inside_1, inside_165, vol_high, rv)
- **Hypothesis**: part of log HAR's lead over EWMA comes from its input (5-minute data), not its form.
  An EWMA fed the same realized variance closes a measurable part of that gap.
- **Model**: `v' = 0.94 v + 0.06 rv`. Lambda stays 0.94, nothing is fitted. Input `rv` as defined in
  `kestrel_models.daily` (overnight return squared plus squared 5-minute returns).
- **Start value**: the mean `rv` of the first 20 sessions, then the recursion over sessions 21 onward.
  The current EWMA uses those 20 twice; this one does not.
- **Needs**: 20 sessions of history. **Test**: one ladder step against `ewma`, QLIKE,
  Diebold-Mariano, one-sided 5%, same window and refit rule as before.
- **It fails if** it does not beat `ewma`. Whether it beats `har_rv_log` is reported, not tested.

## 2. `h001_wide` (1 trial)
- **Hypothesis**: the 1.65 band holds less than 90% because its volatility comes from only 20 sessions,
  not because returns are unusual. For normal returns a 20-session estimate gives 88.5%; research saw
  88.4%. The multiplier that gives 90% with that window is 1.7247 (Student t, 20 degrees).
- **Forecast**: a 90% interval, 0 plus or minus 1.725 x the 20-session rolling volatility of `h001_band`.
  1.725 comes from the formula, not from a search over the data.
- **Reference** (owner, 2026-12-24): `h001_band` on the same days, its interval being 0 plus or minus
  1.65 x the same volatility.
- **Test (this is the trial)**: the interval score at 90%, lower is better: the width, plus 20 x the
  distance by which the return misses the interval (2 / 0.10 = 20). Divided by that day's 20-session
  volatility, the same number for both, so no symbol dominates. Averaged over symbols, then one-sided 5%
  Diebold-Mariano on the daily differences.
- **Coverage check (no second trial)**: the share of returns inside each band against 90%, two-sided 5%,
  with errors that allow for neighbouring days being alike.
- **It passes only if** it wins on the interval score and its own coverage is not rejected. It fails if its
  coverage is rejected. Anything else is inconclusive.
- **Expect little power**: for normal returns the wider band improves the score by only about 0.24%.
  Over the 1,377 research days that is a 22% chance of a pass if the four symbols moved as one, and 53% if
  they were independent. The truth lies in between.
- **Before a live test**: the ledger holds probabilities and variances, not intervals. It would need a new
  target and a scorer rule, both reviewed.

## 3. `har_rv_log_neg` (4 trials: inside_1, inside_165, vol_high, rv)
- **Hypothesis**: a fall raises the next day's volatility more than an equal rise does.
- **Model**: log HAR plus one term: `log(rv_day)` when the day's return was negative, otherwise 0. Five
  coefficients instead of four. Same fit (OLS), same `s2 / 2` correction.
- **Needs**: 22 sessions. **Test**: one ladder step against `har_rv_log`, QLIKE. The models are nested,
  so the pass cutoff must be calibrated by simulation first, as for the other nested pairs.
- **It fails if** it does not beat `har_rv_log` at that cutoff. A sign on the coefficient alone proves
  nothing.
- **Warning**: GJR and EGARCH had the same idea and lost their ladder steps.

## 4. Optional: log HAR with another bias correction (4 trials), NOT DRAFTED
Drafted only if the diagnostics find bias in `har_rv_log`: a mean of realized over forecast variance more
than 5% away from 1, with |t| above 1.96 (rule in `kestrel_validation.loss_diagnostics`, fixed before any
run). That run has not been made yet, so there is no draft.
