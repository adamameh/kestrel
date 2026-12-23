"""Pass cutoffs for ladder tests that do not run at the real ladder's settings."""

from __future__ import annotations

from kestrel_validation.ladder import NESTED
from kestrel_validation.ladder_calibration import LadderCutoffs, PairCutoff


def cutoffs(  # noqa: PLR0913, PLR0917 - test builder
    window: int, refit: int, sessions: int, symbols: int, t_05: float = 1.645, t_025: float = 1.96
) -> LadderCutoffs:
    pairs = tuple(
        PairCutoff(small=a, large=b, reps=1, margin_se=1, t_05=t_05, t_025=t_025,
                   raw_false_pass=0, false_pass=0)
        for a, b in sorted(NESTED)
    )  # fmt: skip
    return LadderCutoffs(window=window, refit=refit, sessions=sessions, symbols=symbols,
                         statistic="mean_loss_difference", pairs=pairs, note="test")  # fmt: skip
