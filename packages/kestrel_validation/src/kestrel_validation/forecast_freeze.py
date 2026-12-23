"""Freeze the forecasters that enter the forward ledger (Phase 5A.2, owner).

The references always enter; a challenger only if it passed its ladder step. Each is
fitted once on the last ``WINDOW`` pre-holdout sessions. Output is reviewed by the
owner in git before anything is registered:

* config/governance/forecast_events.json  the fixed ``vol_high`` cut per symbol: the
  top-tercile boundary of realized variance in that same window;
* config/forecasters/<id>.json            the frozen forecasters.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

from kestrel_models import MODELS, DailySeries
from kestrel_models.forecaster import FrozenForecaster, Target, freeze
from kestrel_validation.forecast_ledger import ForecastIntegrityError
from kestrel_validation.forecast_stats import TestResult
from kestrel_validation.ladder import ALPHA, NESTED, WINDOW
from kestrel_validation.ladder_calibration import LadderCutoffs, calibrated_p
from kestrel_validation.stats import quantile

__all__ = ["freeze_all", "load_cuts", "load_forecasters", "passed_models", "write_frozen"]

VOL: Final[tuple[Target, ...]] = ("inside_1", "inside_165", "vol_high", "rv")


def passed_models(reports: Sequence[dict[str, Any]], cutoffs: LadderCutoffs) -> list[str]:
    """Ladder winners, only from reports judged with exactly these calibrated cutoffs.
    Every pass is checked again here: a lower mean loss, and the pair's own cutoff."""
    out = set()
    for r in reports:
        if r.get("cutoffs") != cutoffs.sha256():
            raise ForecastIntegrityError(
                "a ladder report used other pass cutoffs: run the ladder again")  # fmt: skip
        for s in r["steps"]:
            if s["passed"] is not True:
                continue
            test = s["decided_by"]
            pair = (s["incumbent"], s["challenger"])
            if test["test"] != "diebold_mariano":
                raise ForecastIntegrityError(f"{pair[1]} passed on another test: {test['test']}")
            if not test["mean"] > 0:
                raise ForecastIntegrityError(f"{pair[1]} has no lower mean loss: not a pass")
            res = TestResult(**test)
            p = calibrated_p(res, cutoffs.pair(*pair)) if pair in NESTED else res.p
            if p > ALPHA:
                raise ForecastIntegrityError(f"{pair[1]} is under the calibrated cutoff")
            out.add(str(s["challenger"]))
    return sorted(out)


def freeze_all(
    series: Sequence[DailySeries], passed: Sequence[str], window: int = WINDOW
) -> tuple[dict[str, float], list[FrozenForecaster]]:
    last = [s.slice(max(0, len(s) - window), len(s)) for s in series]
    cuts = {s.symbol: quantile(s.rv, 2 / 3) for s in last}
    out = [
        freeze("coin_flip", "coin_flip", ["up"], last, cuts),
        freeze("base_rate", "base_rate", ["up"], last, cuts),
        freeze("rolling_std", "rolling_std", ["vol_high", "rv"], last, cuts),
        freeze("h001_band", "rolling_std", ["inside_1", "inside_165"], last, cuts),
    ]
    for m in passed:
        if m in {f.forecaster_id for f in out}:
            continue  # a reference that also won its step
        targets: Sequence[Target] = VOL if MODELS[m].kind == "variance" else ("up",)
        out.append(freeze(m, m, targets, last, cuts))
    return cuts, out


def write_frozen(cuts: dict[str, float], fs: Sequence[FrozenForecaster], config: Path) -> None:
    out = config / "forecasters"
    if out.exists() and any(out.iterdir()):
        raise ForecastIntegrityError(f"{out} is not empty: a refit is a new version, ask the owner")
    out.mkdir(parents=True, exist_ok=True)
    note = "vol_high: realized variance (percent squared) above this. Fixed pre-holdout tercile."
    (config / "governance" / "forecast_events.json").write_text(
        json.dumps({"vol_cut": cuts, "note": note}, indent=2) + "\n"
    )
    for f in fs:
        (out / f"{f.forecaster_id}.json").write_text(f.model_dump_json(indent=1) + "\n")


def load_cuts(config: Path) -> dict[str, float]:
    try:
        raw = json.loads((config / "governance" / "forecast_events.json").read_text())["vol_cut"]
        return {str(k): float(v) for k, v in raw.items()}
    except (OSError, ValueError, KeyError, AttributeError) as exc:
        raise ForecastIntegrityError(f"forecast_events.json unusable: {exc}") from exc


def load_forecasters(config: Path) -> list[FrozenForecaster]:
    files = sorted((config / "forecasters").glob("*.json"))
    if not files:
        raise ForecastIntegrityError("no frozen forecasters: run the freeze step first")
    return [FrozenForecaster.model_validate_json(p.read_text()) for p in files]
