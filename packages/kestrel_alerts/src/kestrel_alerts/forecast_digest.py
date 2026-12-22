"""Daily forecast scoreboard for Slack. Forecasts, not trades. Uncomputed = n/a."""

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
    brier: float | None
    log_loss: float | None
    hit_rate: float | None
    base_rate: float | None
    qlike: float | None
    mse: float | None
    verdict: str | None  # last checkpoint's result, None before the first


def _f(v: float | None, digits: int = 4) -> str:
    return NA if v is None else f"{v:.{digits}f}"


def _pct(v: float | None) -> str:
    return NA if v is None else f"{100 * v:.1f}%"


def render_forecast_digest(
    day: date, rows: Sequence[ForecastRow], notes: Sequence[str], now: datetime, *, counted: bool
) -> list[str]:
    head = f"{LABEL}: scoreboard for {day.isoformat()} (generated {et(now)})"
    lines = [head]
    if not counted:
        lines.append("REHEARSAL: local ledger, not counted")
    if not rows:
        lines.append("No forecasters registered.")
    for r in rows:
        loss = (f"QLIKE {_f(r.qlike)} | MSE {_f(r.mse)}" if r.target == "rv" else
                f"Brier {_f(r.brier)} | log loss {_f(r.log_loss)} | "
                f"hit {_pct(r.hit_rate)} vs base {_pct(r.base_rate)}")  # fmt: skip
        lines += [
            f"{clean(r.forecaster)} / {clean(r.target)}: {r.days} days | {loss}",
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
