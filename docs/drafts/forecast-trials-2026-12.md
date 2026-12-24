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
- **Definition**: band = 1.725 x the same 20-session rolling volatility. A new target, `inside_1725`.
  1.725 comes from the formula, not from a search over the data.
- **Test**: coverage over the research window against 90%, two-sided 5%, with errors that allow for
  neighbouring days being alike.
- **It fails if** 90% is rejected. This is a claim about calibration, not about an edge.
- **Open**: a live test needs a reference forecaster for the new target, and that one would count as a
  trial too. The table assumes the constant 90% is the reference and is not counted. Owner to decide.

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
