"""Where did EGARCH first overflow, and is it the data or the model? Read-only.

    uv run python -m kestrel_validation.ladder_diagnose

Repeats the ladder's walk per symbol with the ORIGINAL arithmetic (first converged fit,
no parameter check, no clamp) and stops at the first overflow. It prints that session's
z and parameters, then the plain facts of that session and of the largest move in the fit
window, which is usually what distorted the fit. It changes and excludes nothing.
"""

from __future__ import annotations

import argparse
import itertools
import math
import sys
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Final

from kestrel_core.adjust import CorporateAction
from kestrel_core.bars import Bar
from kestrel_lake.reader import load_actions, load_bars
from kestrel_models import DailySeries, FitError
from kestrel_models.volatility import _ABS_Z, Egarch
from kestrel_validation import ladder

__all__ = ["Overflow", "find_overflow", "session_facts"]

SPLITS: Final = (1.5, 2.0, 3.0, 4.0, 5.0, 8.0, 10.0, 20.0)
NEAR: Final = 0.05  # log distance to a split ratio
BAD_TICK: Final = 5.0  # percent in one bar, mostly undone by the close


@dataclass(frozen=True)
class Overflow:
    symbol: str
    forecast_for: date
    session: date  # the session whose update overflowed
    ret: float
    z: float
    log_var: float  # before that session
    params: dict[str, float]
    fit_first: date
    fit_through: date
    largest: date  # largest absolute return in the fit window
    now: str  # what the repaired model does with the same fit window


def _overflow_at(p: dict[str, float], h: DailySeries) -> tuple[int, float, float] | None:
    v = p["v0"]
    for i, r in enumerate(h.ret):
        z = math.copysign(math.inf, r)
        try:
            z = r / math.sqrt(v)
            nxt = math.exp(p["omega"] + p["alpha"] * (abs(z) - _ABS_Z) + p["gamma"] * z
                           + p["beta"] * math.log(v))  # fmt: skip
        except (ArithmeticError, ValueError):  # overflow, or a variance that fell to zero
            return i, z, math.log(v) if v > 0 else -math.inf
        v = nxt
    return None


def find_overflow(
    s: DailySeries, window: int = ladder.WINDOW, refit: int = ladder.REFIT
) -> Overflow | None:
    m = Egarch()
    p: dict[str, float] | None = None
    fit = s
    for i in range(window, len(s)):
        past = s.slice(i - window, i)
        if (i - window) % refit == 0:
            new = next(m.solutions(past), None)
            if new is not None:
                p, fit = new, past
        hit = _overflow_at(p, past) if p else None
        if p and hit:
            j, z, x = hit
            try:
                m.fit(fit)
                now = "accepts this fit window with other parameters"
            except FitError as exc:
                now = f"counts a failed refit ({exc})"
            big = max(range(len(fit)), key=lambda k: abs(fit.ret[k]))
            return Overflow(s.symbol, s.days[i], past.days[j], past.ret[j], z, x, p,
                            fit.days[0], fit.days[-1], fit.days[big], now)  # fmt: skip
    return None


def session_facts(
    s: DailySeries, day: date, bars: Sequence[Bar], actions: Sequence[CorporateAction]
) -> tuple[list[str], bool]:
    """Facts of one session, and whether they look like a data fault. The missing-bar rule
    already passed, or the ladder's loader would have refused the session."""
    i = s.days.index(day)
    r, rv = s.ret[i], s.rv[i]
    today = [b for b in bars if b.day == day]
    moves = [(100 * math.log(float(b.close) / float(a.close)), b.ts)
             for a, b in itertools.pairwise(today)]  # fmt: skip
    big, at = max(moves, key=lambda m: abs(m[0]))
    near = [a for a in actions if abs((a.ex_date - day).days) <= 7]
    listed = ", ".join(f"{a.kind.value} {a.ex_date} {a.ratio or a.cash}" for a in near)
    out = [f"{day}: return {r:+.2f}%, realized vol {math.sqrt(rv):.2f}%, {len(today)} bars, "
           f"largest 1-minute move {big:+.2f}% at {at:%H:%M} UTC",
           f"  corporate actions within 7 days: {listed or 'none'}"]  # fmt: skip
    ratio = next((k for k in SPLITS if abs(abs(r) / 100 - math.log(k)) < NEAR), None)
    if ratio:
        out.append(f"  SUSPECT: the return is the size of an unadjusted {ratio:g}:1 split")
    tick = abs(big) > BAD_TICK and rv > 4 * r * r
    if tick:
        out.append("  SUSPECT: a large one-bar jump that was undone by the close (bad bar?)")
    return out, bool(ratio or tick)


def _one(task: tuple[str, Path]) -> str:
    symbol, root = task
    s = ladder.load_daily(symbol, root)
    o = find_overflow(s)
    if o is None:
        return f"{symbol}: no overflow in {len(s) - ladder.WINDOW} forecasts"
    acts = load_actions(root, [symbol])
    lines, suspect = [], False
    for d in dict.fromkeys((o.session, o.largest)):
        bars = load_bars(root, symbol, d - timedelta(days=1), d)
        facts, bad = session_facts(s, d, bars, acts)
        lines += facts
        suspect |= bad
    ps = " ".join(f"{k}={o.params[k]:.6g}" for k in ("omega", "alpha", "gamma", "beta", "v0"))
    reading = "MODEL FAULT: no sign of a bad bar or an unadjusted split"
    if suspect:
        reading = "DATA FAULT POSSIBLE: check the session marked SUSPECT against another source"
    return "\n  ".join([
        f"{symbol}: first overflow at session {o.session}, forecasting {o.forecast_for}",
        f"z={o.z:.6g} return={o.ret:+.3f}% log variance before={o.log_var:.4g}",
        f"params: {ps}", f"fitted on {o.fit_first}..{o.fit_through}",
        f"the repaired model {o.now}", "overflow session, then largest move in the fit window:",
        *lines, f"READING: {reading}",
    ])  # fmt: skip


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Find where EGARCH first overflowed, and why.")
    ap.add_argument("--jobs", type=int, default=4)
    args = ap.parse_args(argv)
    ladder.refuse_sealed_rows()
    with ProcessPoolExecutor(args.jobs) as ex:
        for text in ex.map(_one, [(s, ladder.RESEARCH_LAKE) for s in ladder.SYMBOLS]):
            sys.stdout.write(text + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
