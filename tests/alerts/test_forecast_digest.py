"""The forecast scoreboard text: labelled, escaped, and n/a when uncomputed."""

from __future__ import annotations

from datetime import UTC, date, datetime

from kestrel_alerts.forecast_digest import (
    LABEL,
    ForecastRow,
    forecast_deliverable,
    render_forecast_digest,
)

NOW, DAY = datetime(2027, 1, 5, 22, tzinfo=UTC), date(2027, 1, 5)
EMPTY = ForecastRow("coin_flip", "up", 0, 0, None, None, None, None, None, None, None, None)


def test_label_and_uncomputed_values() -> None:
    lines = render_forecast_digest(DAY, [EMPTY], [], NOW, counted=False)
    text = "\n".join(lines)
    assert lines[0].startswith(LABEL)
    assert "REHEARSAL" in lines[1]
    assert "Brier n/a | log loss n/a | hit n/a vs base n/a" in text
    assert "missed n/a" in text
    assert "beats baseline: n/a (no checkpoint yet)" in text
    assert "REHEARSAL" not in "\n".join(render_forecast_digest(DAY, [], [], NOW, counted=True))


def test_variance_rows_and_escaping() -> None:
    row = ForecastRow("har", "rv", 60, 1, 2, None, None, None, None, 0.25, 1.5, "no at day 60")
    d = forecast_deliverable(DAY, [row], ["<!channel> @here\nfake"], NOW, counted=True)
    text = d.payload["text"]
    assert "QLIKE 0.2500 | MSE 1.5000" in text
    assert "<!channel>" not in text
    assert "@here" not in text
    assert "\nfake" not in text
    assert text.startswith(f"*{LABEL}")
