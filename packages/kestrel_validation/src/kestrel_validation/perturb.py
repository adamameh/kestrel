"""Parameter perturbation (Phase 4C): how much does performance degrade when each
numeric parameter moves a little, one at a time?

Steps (owner, Phase 4C):

* +/-20% on every numeric parameter: indicator periods (rounded half-up; when
  rounding gives the same integer it moves by 1), non-timing constants (skipped at
  0), expected-range multiples, stop ATR period, stop multiple, stop percent, target R multiple and
  max_bars_held.
* -2, -1, +1, +2 BARS on timing parameters, because timing is a classic overfit:
  entry_start_minutes, entry_cutoff_minutes, and any constant compared with
  minutes_since_open or minutes_to_close. A bar is the spec's bar size in minutes.
  Values that would go below 0 are skipped.
* risk_fraction is NOT perturbed (it scales P&L, not the edge). Also not perturbed:
  max_entries_per_day, a frequency limit and not a signal parameter.

A variant the schema rejects (for example a period below its minimum) is listed as
skipped with the reason. Every variant that is run is a REAL trial: it goes through
``run_trial``, is recorded, counts toward DSR and the weekly cap (owner: sweeps
count in full).

Cliff: a single step that loses more than ``cliff_threshold`` (default 0.5 = 50%)
of the baseline per-session Sharpe. Any cliff, or a variant that errored, marks the
candidate ``fragile``. ``fragile`` is None ("n/a") when it cannot be judged: the
baseline Sharpe is <= 0 or undefined, no variant ran, or any variant was REFUSED
(for example the weekly cap filled up mid-sweep under concurrency), because an
incomplete sweep is neither robust nor fragile. The Phase 4D perturbation gate judges it.
"""

from __future__ import annotations

import copy
import hashlib
import json
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final, Literal

from pydantic import JsonValue, ValidationError

from kestrel_core.strategy_spec import StrategySpec

__all__ = [
    "Perturbation",
    "PerturbationReport",
    "PerturbationRow",
    "perturbations",
    "summarize",
]

_PERIOD_KINDS: Final = {"sma", "ema", "ret", "rolling_high", "rolling_low", "atr"}
_MULTIPLE_KINDS: Final = {"expected_range_upper", "expected_range_lower"}
_TIMING_KINDS: Final = {"minutes_since_open", "minutes_to_close"}
_PCT_STEPS: Final = (("-20%", Decimal("0.8")), ("+20%", Decimal("1.2")))
_BAR_STEPS: Final = (-2, -1, 1, 2)
DEFAULT_CLIFF: Final = 0.5

Path = tuple[str | int, ...]


@dataclass(frozen=True)
class Perturbation:
    param: str  # e.g. "entry.all_of[0].right.value"
    step: str  # "-20%", "+20%", "-2 bars", ...
    base_value: str
    new_value: str | None
    spec: StrategySpec | None  # None: skipped
    skipped: str | None = None


def _label(path: Path) -> str:
    out = ""
    for p in path:
        out += f"[{p}]" if isinstance(p, int) else (f".{p}" if out else p)
    return out


def _get(d: Any, path: Path) -> Any:
    for p in path:
        d = d[p]
    return d


def _set(d: Any, path: Path, value: Any) -> None:
    for p in path[:-1]:
        d = d[p]
    d[path[-1]] = value


def _round_int(x: Decimal) -> int:
    return int(x.to_integral_value(rounding=ROUND_HALF_UP))


def _pct_int(v: int, mult: Decimal) -> int:
    n = _round_int(Decimal(v) * mult)
    if n == v:
        n = v - 1 if mult < 1 else v + 1
    return n


def _params(data: dict[str, Any]) -> list[tuple[Path, Literal["int", "dec", "float", "timing"]]]:
    """Every perturbable numeric parameter, in a fixed order."""
    out: list[tuple[Path, Literal["int", "dec", "float", "timing"]]] = []
    for cond in ("entry", "exit"):
        c = data.get(cond)
        if c is None:
            continue
        for i, cmp_ in enumerate(c["all_of"]):
            sides = {"left": cmp_["left"], "right": cmp_["right"]}
            for side, opnd in sides.items():
                path: Path = (cond, "all_of", i, side)
                kind = opnd["kind"]
                if kind in _PERIOD_KINDS:
                    out.append(((*path, "period"), "int"))
                elif kind in _MULTIPLE_KINDS:
                    out.append(((*path, "multiple"), "float"))
                elif kind == "const":
                    other = sides["right" if side == "left" else "left"]["kind"]
                    out.append(((*path, "value"), "timing" if other in _TIMING_KINDS else "float"))
    stop = data["stop"]
    if stop["kind"] == "atr":
        out += [(("stop", "period"), "int"), (("stop", "multiple"), "dec")]
    else:
        out.append((("stop", "pct"), "dec"))
    if data.get("target") is not None:
        out.append((("target", "r_multiple"), "dec"))
    if data.get("max_bars_held") is not None:
        out.append((("max_bars_held",), "int"))
    out += [(("entry_start_minutes",), "timing"), (("entry_cutoff_minutes",), "timing")]
    return out


Step = tuple[str, Any, str | None]  # (label, new value or None, why skipped)


def _steps(v: Any, kind: Literal["int", "dec", "float", "timing"], bar_minutes: int) -> list[Step]:
    out: list[Step] = []
    if kind == "timing":
        for k in _BAR_STEPS:
            label = f"{k:+d} bar{'s' if abs(k) > 1 else ''}"
            nv = v + k * bar_minutes
            out.append((label, nv, None) if nv >= 0 else (label, None, "below 0"))
        return out
    for label, mult in _PCT_STEPS:
        if kind == "int":
            out.append((label, _pct_int(int(v), mult), None))
        elif kind == "dec":
            out.append((label, str((Decimal(str(v)) * mult).normalize()), None))
        elif float(v) == 0.0:
            out.append((label, None, "zero: a percentage step is undefined"))
        else:
            out.append((label, float(v) * float(mult), None))
    return out


def perturbations(spec: StrategySpec) -> list[Perturbation]:
    base = spec.model_dump(mode="json")
    out: list[Perturbation] = []
    n = 0
    for path, kind in _params(base):
        v = _get(base, path)
        for label, nv, why_skip in _steps(v, kind, spec.bar_minutes):
            if nv is None:
                out.append(Perturbation(_label(path), label, str(v), None, None, why_skip))
                continue
            n += 1
            data = copy.deepcopy(base)
            _set(data, path, nv)
            data["strategy_id"] = f"{spec.strategy_id[:56]}-p{n:03d}"
            try:
                variant = StrategySpec.model_validate(data)
            except ValidationError as exc:
                why = f"schema rejects it: {exc.errors()[0]['msg']}"[:200]
                out.append(Perturbation(_label(path), label, str(v), str(nv), None, why))
                continue
            out.append(Perturbation(_label(path), label, str(v), str(nv), variant))
    return out


@dataclass(frozen=True)
class PerturbationRow:
    param: str
    step: str
    base_value: str
    new_value: str | None
    status: Literal["ok", "error", "refused", "skipped"]
    detail: str | None = None
    strategy_id: str | None = None
    spec_hash: str | None = None
    n_trades: int | None = None
    sharpe: float | None = None
    total_return: float | None = None
    degradation: float | None = None  # (base - variant) / base Sharpe; None = n/a
    cliff: bool = False

    def as_json(self) -> dict[str, JsonValue]:
        return asdict(self)


@dataclass(frozen=True)
class PerturbationReport:
    base_sharpe: float | None
    cliff_threshold: float
    rows: tuple[PerturbationRow, ...]

    @property
    def n_run(self) -> int:
        return sum(r.status in ("ok", "error") for r in self.rows)

    @property
    def worst_degradation(self) -> float | None:
        ds = [r.degradation for r in self.rows if r.degradation is not None]
        return max(ds) if ds else None

    @property
    def cliffs(self) -> tuple[str, ...]:
        return tuple(sorted({r.param for r in self.rows if r.cliff}))

    @property
    def fragile(self) -> bool | None:
        if self.base_sharpe is None or self.base_sharpe <= 0 or self.n_run == 0:
            return None
        if any(r.status == "refused" for r in self.rows):
            return None  # incomplete sweep
        return bool(self.cliffs) or any(r.status == "error" for r in self.rows)

    def summary(self) -> dict[str, JsonValue]:
        return {
            "base_sharpe": self.base_sharpe,
            "cliff_threshold": self.cliff_threshold,
            "n_variants_run": self.n_run,
            "n_skipped": sum(r.status == "skipped" for r in self.rows),
            "n_errors": sum(r.status == "error" for r in self.rows),
            "n_refused": sum(r.status == "refused" for r in self.rows),
            "worst_degradation": self.worst_degradation,
            "cliff_params": list(self.cliffs),
            "fragile": self.fragile,
        }

    def to_json(self) -> dict[str, Any]:
        return {**self.summary(), "rows": [r.as_json() for r in self.rows]}

    def sha256(self) -> str:
        blob = json.dumps(self.to_json(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode()).hexdigest()


def degradation(base: float | None, variant: float | None) -> float | None:
    if base is None or base <= 0:
        return None
    v = 0.0 if variant is None else variant  # no trades / flat: no edge left
    return (base - v) / base


def summarize(
    base_sharpe: float | None,
    rows: Sequence[PerturbationRow],
    cliff_threshold: float = DEFAULT_CLIFF,
) -> PerturbationReport:
    out = []
    for r in rows:
        if r.status != "ok":
            out.append(r)
            continue
        d = degradation(base_sharpe, r.sharpe)
        out.append(replace(r, degradation=d, cliff=d is not None and d > cliff_threshold))
    return PerturbationReport(base_sharpe, cliff_threshold, tuple(out))
