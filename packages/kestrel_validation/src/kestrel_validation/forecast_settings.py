"""One hashed list of every setting that decides what a live forecast means (audit B).

``config/governance/forecast_settings.json`` is reviewed by the owner in git. A job compares
it with the settings its own code and config really use; any difference stops the run. New
forecasts carry its hash, so each ledger entry says under which settings it was made.

ROLLOUT, so that the image can be rolled back one step (owner, 2026-12-24):

* B1, ``WRITE_NEW_FORMAT = False``: reads old and new records, writes only old ones.
* B2, ``WRITE_NEW_FORMAT = True``: also writes the settings hash, the snapshot's ``feed`` and
  the new miss reasons, and requires the hash on every new forecast.

Images older than B1 cannot read what B2 writes: after B2 has run, never go back past B1.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from kestrel_lake.schemas import FORWARD_FEED, SIP_LAG
from kestrel_models.base import P_MAX, P_MIN, DailySeries, FitError, library_versions
from kestrel_models.daily import MIN_COVERAGE, STEP
from kestrel_models.forecaster import BANDS, Target
from kestrel_validation.forecast_daily import READY_AFTER
from kestrel_validation.forecast_freeze import load_cuts, load_forecasters
from kestrel_validation.forecast_ledger import load_alpha_plan
from kestrel_validation.forecast_scorer import BASELINE
from kestrel_validation.ladder import SYMBOLS

__all__ = ["WRITE_NEW_FORMAT", "ForecastSettings", "Limits", "SettingsMismatch",
           "check_settings", "recorded_settings", "settings_in_use"]  # fmt: skip

WRITE_NEW_FORMAT: bool = False
_FROZEN = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class SettingsMismatch(RuntimeError):  # noqa: N818 - a refusal to run
    """The code does not run with the reviewed settings."""


class Limits(BaseModel):
    """Wide on purpose: only a unit or price error leaves them, never a market move."""

    model_config = _FROZEN
    max_abs_return: float = 50.0  # percent, one session
    min_variance: float = 1e-3  # percent squared: a session with 0.03% volatility
    max_variance: float = 2500.0  # percent squared: 50%

    def problem(self, s: DailySeries) -> str | None:
        """Which session breaks a limit. Never the value: the text may reach a log."""
        for d, r, v in zip(s.days, s.ret, s.rv, strict=True):
            if not abs(r) <= self.max_abs_return:
                return f"{s.symbol} {d}: return out of range"
            if not self.min_variance <= v <= self.max_variance:
                return f"{s.symbol} {d}: realized variance out of range"
        return None

    def forecast_problem(self, symbol: str, values: dict[Target, float]) -> str | None:
        v = values.get("rv")
        if v is not None and not self.min_variance <= v <= self.max_variance:
            return f"{symbol}: variance forecast out of range"
        return None


LIMITS: Final = Limits()


class ForecastSettings(BaseModel):
    model_config = _FROZEN
    feed: str
    symbols: tuple[str, ...]
    forward_start: date
    ready_after_minutes: float  # after the close
    sip_lag_minutes: float
    lock_minutes: int
    checkpoints: dict[int, float]  # resolved days -> alpha
    baselines: dict[Target, str]
    bands: dict[Target, float]
    probability_range: tuple[float, float]
    vol_cut: dict[str, float]
    min_coverage: float
    step_minutes: float
    limits: Limits
    forecasters: dict[str, str] = Field(min_length=1)  # id -> version hash
    libraries: dict[str, str]

    @property
    def sha256(self) -> str:
        blob = json.dumps(self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()


def settings_in_use(config: Path, *, forward_start: date) -> ForecastSettings:
    """What this code and this config directory would really do."""
    plan, fs = load_alpha_plan(), load_forecasters(config)
    if len({f.forecaster_id for f in fs}) != len(fs):
        raise FitError("two frozen forecasters share one name")
    return ForecastSettings(
        feed=FORWARD_FEED, symbols=SYMBOLS, forward_start=forward_start,
        ready_after_minutes=READY_AFTER.total_seconds() / 60,
        sip_lag_minutes=SIP_LAG.total_seconds() / 60, lock_minutes=plan.lock_minutes,
        checkpoints={c.days: c.alpha for c in plan.checkpoints}, baselines=BASELINE, bands=BANDS,
        probability_range=(P_MIN, P_MAX), vol_cut=load_cuts(config), min_coverage=MIN_COVERAGE,
        step_minutes=STEP.total_seconds() / 60, limits=LIMITS,
        forecasters={f.forecaster_id: f.version for f in fs}, libraries=library_versions(),
    )  # fmt: skip


def recorded_settings(config: Path) -> ForecastSettings:
    path = config / "governance" / "forecast_settings.json"
    try:
        return ForecastSettings.model_validate_json(path.read_text())
    except (OSError, ValidationError) as exc:
        raise SettingsMismatch(f"forecast_settings.json unusable: {type(exc).__name__}") from exc


def check_settings(config: Path, *, forward_start: date) -> str:
    """The hash of the reviewed settings, if they are the ones in use. Otherwise raises."""
    want, have = recorded_settings(config), settings_in_use(config, forward_start=forward_start)
    a, b = want.model_dump(mode="json"), have.model_dump(mode="json")
    differ = sorted(k for k in a if a[k] != b[k])
    if differ:
        raise SettingsMismatch(f"settings differ from the reviewed file: {', '.join(differ)}")
    return want.sha256
