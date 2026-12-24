"""The forecast scoreboard as text, shared by the local rehearsal and the official job.
Counts, job health and recorded checkpoint verdicts; never a running score."""

from __future__ import annotations

from datetime import datetime

from kestrel_alerts.forecast_digest import ForecastRow, render_forecast_digest
from kestrel_core.market_calendar import MarketCalendar
from kestrel_validation.forecast_daily import DailyReport
from kestrel_validation.forecast_ledger import ForecastLedger
from kestrel_validation.forecast_scorer import score


def digest_lines(
    ledger: ForecastLedger, rep: DailyReport, now: datetime, *, counted: bool
) -> list[str]:
    said: dict[tuple[str, str], list[str]] = {}
    for run in ledger.checkpoint_runs():
        for c in run.tests:
            word = "yes" if c.beats_baseline else "no"
            said.setdefault((c.version, c.target), []).append(
                f"{word} at day {run.days} (mean loss {c.mean:+.4f} better, p={c.p:.4f})"
            )
    verdict = {k: ", ".join(v) for k, v in said.items()}
    rows = [ForecastRow(
        s.forecaster_id, s.target, s.days, s.unresolved,
        rep.missed.get(s.forecaster_id, 0) + s.excluded,
        verdict.get((s.version, s.target)),
    ) for s in score(ledger, counts_only=True)]  # fmt: skip
    day = rep.session or MarketCalendar.exchange_date(now)
    made = sum(b.data_session == day for b in ledger.batches())
    lost = sum(len(m.versions) for m in ledger.missed() if m.data_session == day)
    notes = [f"today: {made} forecasts in the ledger, {lost} missed; ledger chain ok"]
    notes += [f"{k} is warming up ({v})" for k, v in rep.waiting.items()]
    voids = sorted(ledger.voided())
    days = f" ({', '.join(map(str, voids))})" if voids else ""
    notes.append(f"void days, exchange closed unexpectedly, never scored: {len(voids)}{days}")
    notes += [f"{k} was refused: {v}" for k, v in rep.refused.items()]
    notes += [f"{d} is unresolved: {v}" for d, v in rep.unresolved.items()]
    for x in ledger.exclusions():
        notes.append(f"{x.symbol} {x.session} is excluded, its forecasts count as missing: "
                     f"{x.fault} (approved by {x.approved_by} {x.approved_on})")  # fmt: skip
    if rep.problem:
        notes.append(rep.problem)
    return render_forecast_digest(day, rows, notes, now, counted=counted)
