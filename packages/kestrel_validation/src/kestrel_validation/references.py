"""Reference results on daily bars (F56, P04): buy-and-hold and the 50/200 crossover.

    uv run python -m kestrel_validation.references [--start D] [--end D]

References, NOT candidates and NOT gates: they show what doing nothing clever earned over
the same days. They hold overnight, which the intraday backtester cannot, so they are
computed here on daily bars, through the sealed reader (pre-holdout data only).

* Dividends are included. Before costs: ``trades`` says how much that flatters a rule.
* The crossover holds the symbol while the 50-session mean of its total-return index is
  above the 200-session mean, else cash at 0%. It is decided on a completed close and
  traded at the NEXT session's open (rule 6): the overnight move belongs to the old
  position, the open-to-close move to the new one.
* Both cover the same sessions: from ``start``, or the first day the crossover is warm.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Final

from kestrel_lake.holdout import load_policy
from kestrel_lake.reader import load_actions, load_bars, read_sessions
from kestrel_models.base import FitError
from kestrel_validation.daily_prices import DayPrice, daily_prices
from kestrel_validation.ladder import (
    RESEARCH_LAKE,
    SYMBOLS,
    refuse_sealed_rows,
    research_session,
)
from kestrel_validation.stats import compounded_return, max_drawdown, sharpe

__all__ = ["FAST", "SLOW", "Reference", "crossover_positions", "load_prices", "references"]

FAST: Final = 50
SLOW: Final = 200


@dataclass(frozen=True)
class Reference:
    symbol: str
    name: str
    first_day: date
    last_day: date
    sessions: int
    total_return: float
    sharpe: float | None  # per session, not annualized
    max_drawdown: float
    days_held: int  # sessions that ended holding the symbol
    trades: int  # buys plus sells, a final sale not included


def crossover_positions(prices: Sequence[DayPrice]) -> list[bool | None]:
    """Position wanted after each close (None until ``SLOW`` closes exist)."""
    index, level = [], 0.0
    for p in prices:
        level += p.ret / 100
        index.append(math.exp(level))
    out: list[bool | None] = []
    for i in range(len(index)):
        if i + 1 < SLOW:
            out.append(None)
            continue
        fast = math.fsum(index[i + 1 - FAST : i + 1]) / FAST
        slow = math.fsum(index[i + 1 - SLOW : i + 1]) / SLOW
        out.append(fast > slow)
    return out


def _summary(
    symbol: str, name: str, prices: Sequence[DayPrice], held: Sequence[tuple[bool, bool]]
) -> Reference:
    """``held[i]``: (position overnight into session i, position from its open on)."""
    returns = []
    for p, (night, day) in zip(prices, held, strict=True):
        growth = (p.open / p.base if night else 1.0) * (p.close / p.open if day else 1.0)
        returns.append(growth - 1.0)
    return Reference(
        symbol, name, prices[0].day, prices[-1].day, len(prices), compounded_return(returns),
        sharpe(returns), max_drawdown(returns), sum(d for _, d in held),
        sum(n != d for n, d in held),
    )  # fmt: skip


def references(
    symbol: str, prices: Sequence[DayPrice], start: date | None = None, end: date | None = None
) -> tuple[Reference, Reference]:
    """(buy-and-hold, crossover) over the same sessions. Earlier prices only warm up."""
    want = crossover_positions(prices)
    idx = [
        i for i in range(1, len(prices))
        if want[i - 1] is not None and (start is None or prices[i].day >= start)
        and (end is None or prices[i].day <= end)
    ]  # fmt: skip
    if len(idx) < 2:
        raise FitError(f"{symbol}: fewer than 2 sessions after a {SLOW}-session warm-up")
    if start is not None and any(start <= p.day < prices[idx[0]].day for p in prices):
        raise FitError(f"{symbol}: not warm on {start}; the first possible day is "
                       f"{prices[idx[0]].day}")  # fmt: skip
    window = [prices[i] for i in idx]
    # Both start in cash and buy, if at all, at the first open.
    hold = [(k > 0, True) for k in range(len(idx))]
    cross, before = [], False
    for i in idx:
        now = bool(want[i - 1])  # decided on the previous close
        cross.append((before, now))
        before = now
    return (_summary(symbol, "buy_and_hold", window, hold),
            _summary(symbol, f"sma_{FAST}_{SLOW}", window, cross))  # fmt: skip


def load_prices(symbol: str, root: Path = RESEARCH_LAKE) -> list[DayPrice]:
    """Every pre-holdout session, through the sealed reader."""
    last = load_policy().holdout_start - timedelta(days=1)
    sessions = [research_session(s) for s in sorted(read_sessions(root), key=lambda s: s.day)]
    bars = load_bars(root, symbol, sessions[0].day, last)
    return daily_prices(symbol, bars, load_actions(root, [symbol]), sessions)


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Buy-and-hold and 50/200 crossover, pre-holdout.")
    ap.add_argument("--start", type=date.fromisoformat)
    ap.add_argument("--end", type=date.fromisoformat)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    sealed = load_policy().holdout_start
    if any(d is not None and d >= sealed for d in (args.start, args.end)):
        sys.stdout.write(f"REFUSED: the window must end before the holdout ({sealed})\n")
        return 2
    refuse_sealed_rows()
    with ProcessPoolExecutor(len(SYMBOLS)) as ex:
        prices = list(ex.map(load_prices, SYMBOLS))
    rows = [r for s, p in zip(SYMBOLS, prices, strict=True)
            for r in references(s, p, args.start, args.end)]  # fmt: skip
    if args.json:
        sys.stdout.write(json.dumps([asdict(r) for r in rows], default=str, indent=1) + "\n")
        return 0
    sys.stdout.write("References, not candidates. Dividends included, before costs.\n")
    for r in rows:
        s = "n/a" if r.sharpe is None else f"{r.sharpe:.3f}"
        sys.stdout.write(
            f"{r.symbol} {r.name:<13} {r.first_day}..{r.last_day} return {r.total_return:+.1%} "
            f"sharpe/day {s} max drawdown {r.max_drawdown:.1%} "
            f"held {r.days_held}/{r.sessions} trades {r.trades}\n"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
