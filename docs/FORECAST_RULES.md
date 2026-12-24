# Forecast rules, fixed before any forward score exists

Owner approved, 2026-12-24. The first forward score is written on 2026-12-29 after the close.
These rules were committed before that. A change after that date needs a new owner decision in
[DECISIONS.md](DECISIONS.md), with the reason and the scores already seen.

## Checkpoints
- Verdicts only at 60, 120 and 250 resolved days, with alpha 0.005, 0.015 and 0.03: one 5% error
  budget (`config/governance/forecast_alpha.json`). Nothing is tested in between or after.
- Each test is one-sided against the target's reference. Holm runs over every registered trial.
- A verdict is a ledger entry, written once and never recomputed.
- **Running scores are hidden** on the scoreboard and in the Slack digest. Between checkpoints they
  show counts and job health only; at a checkpoint they show its recorded verdict. Hiding is a rule for
  people: the outcomes are in the ledger, so nobody computes a score from it early.
- The hiding needs the next forecast image. Until it runs, the current image writes running scores to
  `scoreboard/<day>.json` in the forward bucket from 2026-12-29 on: do not open those files, and keep
  the Slack digest paused.

## How many trials
- **14 for live tests**: every registered (version, target) pair. Forward data is untouched, so only
  what is tested on it counts.
- **35 for research claims**: everything ever tried on the research data. 14 registered, 17 tried and
  rejected (momentum 1; GARCH, GJR, EGARCH and raw HAR-RV 4 each), and 4 for the first EGARCH
  version, which crashed and has no ledger entry. 31 of the 35 have a result.
- Any statement that a model "won" in research names the 35. Any live verdict names the 14.

## Holdout (rule now, code later)
No forecaster can read the sealed holdout today, and this file does not allow it. When the owner
approves that path, each model is judged once, against its benchmark, on mean daily loss improvement:
- **PASS**: beats its benchmark in a one-sided 5% test. All models tested on the holdout share that
  one 5% (Holm). It is separate from the 5% of the forward checkpoints.
- **FAIL**: the improvement is below the 5th percentile of what the research estimate predicts for a
  period of that length (resampled blocks of the research daily loss differences).
- **INCONCLUSIVE**: anything else. Missing the 5% test alone is not FAIL. A result that meets both PASS
  and FAIL (a real gain, but far below the research one) is INCONCLUSIVE too (owner, 2026-12-24).
- `har_rv_log` was designed after seeing research results, so its research estimate is probably too
  high and FAIL is more likely than 5% even if it has a smaller real edge.

## Decay
- One limit per model on its rolling 60-session mean loss. It is set from research losses, by the
  same block resampling, to give about one false alarm per model every two years (504 sessions).
- Crossing it opens a review. It never retunes, refits, removes or re-tests a model.
- Only governance code may compare a model with its limit, and it reports only "crossed" or "not
  crossed", so the check does not show running scores. That code is not built yet.
- The limits come from `python -m kestrel_validation.loss_diagnostics`.
