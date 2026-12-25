"""Daily forecast scoreboard for Slack. Forecasts, not trades. Uncomputed = n/a.

No running scores (docs/FORECAST_RULES.md): a row has no field for one. Between checkpoints
it shows counts; at a checkpoint, the verdict the ledger recorded."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Final

from kestrel_alerts.dispatch import Deliverable
from kestrel_alerts.formatting import NA, clean, et

__all__ = ["LABEL", "ForecastRow", "forecast_deliverable", "render_forecast_digest"]

LABEL: Final = "FORECASTS, NOT TRADES"


@dataclass(frozen=True)
class ForecastRow:
    forecaster: str
    target: str
    days: int
    unresolved: int
    missed: int | None
    verdict: str | None  # the recorded checkpoint results, None before the first


def render_forecast_digest(
    day: date, rows: Sequence[ForecastRow], notes: Sequence[str], now: datetime, *, counted: bool
) -> list[str]:
    head = f"{LABEL}: scoreboard for {day.isoformat()} (generated {et(now)})"
    lines = [head]
    if not counted:
        lines.append("REHEARSAL: local ledger, not counted")
    if not rows:
        lines.append("No forecasters registered.")
    else:
        lines.append("Scores are shown only at checkpoints.")
    for r in rows:
        lines += [
            f"{clean(r.forecaster)} / {clean(r.target)}: {r.days} days",
            f"  unresolved {r.unresolved}, missed {NA if r.missed is None else r.missed} | "
            f"beats baseline: {clean(r.verdict) if r.verdict else f'{NA} (no checkpoint yet)'}",
        ]
    return lines + [f"note: {clean(n)}" for n in notes]


def forecast_deliverable(
    day: date, rows: Sequence[ForecastRow], notes: Sequence[str], now: datetime, *, counted: bool
) -> Deliverable:
    lines = render_forecast_digest(day, rows, notes, now, counted=counted)
    return Deliverable(
        kind="forecast_digest",
        key=f"forecast-digest:{day.isoformat()}",
        payload={"text": "\n".join([f"*{lines[0]}*", *lines[1:]])},
        meta={"day": day.isoformat(), "rows": str(len(rows))},
    )
