"""Report-only diagnostics of one backtest (F56; P01-P03 in docs/DECISIONS.md).

NOT GATES. Nothing here decides anything: no gate, harness or ledger module may import this
file (static guard), and making any figure a gate needs a new owner decision (rule 12).
They describe trades a recorded trial already made, so they cost no trial. A NEW spec
written because of them is a new trial like any other.

* P01 ``by_time_of_day``: net P&L by the time of ENTRY. Edges follow the session calendar:
  first hour, last hour ("close"), and the time between them cut in half, so an early
  close moves every edge.
* P02 ``without_best``: the result without its best sessions (the best 10, and the best 1%).
  A result that vanishes rests on a few days. Removing winners always lowers it.
* P03 ``per_trade``: expectancy and win/loss ratio beside the win rate, which says nothing alone.
* P05 ``not_live_comparable``: the spec's volume-based indicators. History is SIP, live data
  IEX only, so such a signal will not see live what it saw here. A flag, not a block.

A value that cannot be computed is None ("n/a"), never 0.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Final

from kestrel_backtester.engine import BacktestResult
from kestrel_core.market_calendar import MarketCalendar, Session
from kestrel_core.strategy_spec import StrategySpec
from kestrel_core.trades import PaperTrade
from kestrel_validation.stats import compounded_return, sharpe

__all__ = ["BUCKETS", "Bucket", "PerTrade", "WithoutBest", "bucket_of", "by_time_of_day",
           "diagnose", "headline", "per_trade", "without_best"]  # fmt: skip

BUCKETS: Final = ("first_hour", "midday", "afternoon", "close")
HOUR: Final = timedelta(hours=1)
BEST_DAYS: Final = 10
BEST_SHARE: Final = 0.01


@dataclass(frozen=True)
class PerTrade:
    trades: int
    win_rate: float | None  # a trade at exactly 0 is neither a win nor a loss
    expectancy: float | None  # mean net P&L per trade, $
    avg_win: float | None
    avg_loss: float | None  # negative
    win_loss_ratio: float | None  # avg win / |avg loss|; None without wins or losses


@dataclass(frozen=True)
class Bucket:
    name: str
    net_pnl: float
    stats: PerTrade


@dataclass(frozen=True)
class WithoutBest:
    rule: str
    removed: int
    total_return: float | None  # compounded over the sessions that remain
    sharpe: float | None  # per session, not annualized


def _mean(xs: Sequence[Decimal]) -> float | None:
    return float(sum(xs, Decimal(0)) / len(xs)) if xs else None


def per_trade(trades: Sequence[PaperTrade]) -> PerTrade:
    pnl = [t.net_pnl for t in trades]
    win, loss = _mean([p for p in pnl if p > 0]), _mean([p for p in pnl if p < 0])
    return PerTrade(
        trades=len(pnl), win_rate=sum(p > 0 for p in pnl) / len(pnl) if pnl else None,
        expectancy=_mean(pnl), avg_win=win, avg_loss=loss,
        win_loss_ratio=None if win is None or loss is None else win / -loss,
    )  # fmt: skip


def bucket_of(trade: PaperTrade, s: Session) -> str:
    """The part of the session the trade was entered in."""
    t = trade.entry_ts
    if not s.open_utc <= t < s.close_utc:
        raise ValueError(f"trade {trade.trade_id} was entered outside its session")
    edge = min(HOUR, (s.close_utc - s.open_utc) / 3)  # an hour on every real session
    first, last = s.open_utc + edge, s.close_utc - edge
    if t < first:
        return BUCKETS[0]
    if t >= last:
        return BUCKETS[3]
    return BUCKETS[1] if t < first + (last - first) / 2 else BUCKETS[2]


def by_time_of_day(trades: Sequence[PaperTrade], calendar: MarketCalendar) -> tuple[Bucket, ...]:
    """Every bucket, also the empty ones; their P&L adds up to the whole."""
    found: dict[str, list[PaperTrade]] = {b: [] for b in BUCKETS}
    for t in trades:
        s = calendar.session_on(MarketCalendar.exchange_date(t.entry_ts))
        if s is None:
            raise ValueError(f"trade {t.trade_id} was entered on a day without a session")
        found[bucket_of(t, s)].append(t)
    return tuple(Bucket(b, float(sum((t.net_pnl for t in ts), Decimal(0))), per_trade(ts))
                 for b, ts in found.items())  # fmt: skip


def without_best(returns: Sequence[float]) -> tuple[WithoutBest, ...]:
    """``returns``: one net return per session, sessions without a trade included."""
    ordered = sorted(returns, reverse=True)
    out = []
    share = math.ceil(BEST_SHARE * len(ordered))
    for rule, n in (
        (f"best {BEST_DAYS} days", BEST_DAYS),
        (f"best {BEST_SHARE:.0%} of days", share),
    ):
        # The compounded total does not depend on the order of the sessions.
        rest = ordered[n:]
        ok = len(rest) >= 2
        out.append(WithoutBest(rule, min(n, len(ordered)),
                               compounded_return(rest) if ok else None,
                               sharpe(rest) if ok else None))  # fmt: skip
    return tuple(out)


def diagnose(
    spec: StrategySpec,
    result: BacktestResult,
    returns: Sequence[float],
    sessions: Sequence[date],
    calendar: MarketCalendar,
) -> dict[str, Any]:
    """The JSON report of one run. ``sessions``: the day of each return."""
    if spec.spec_hash() != result.stamp.spec_hash:
        raise ValueError("this result is not of this spec")
    if not sessions or len(sessions) != len(returns):
        raise ValueError("one session per return is needed")
    return {
        "note": "Diagnostics only, not gates.",
        "strategy_id": result.strategy_id,
        "stress": result.stress,
        "window": {"first_day": str(sessions[0]), "last_day": str(sessions[-1])},
        "stamp": result.stamp.as_json(),
        "not_live_comparable": list(spec.not_live_comparable),
        "per_trade": asdict(per_trade(result.trades)),
        "by_entry_time": [asdict(b) for b in by_time_of_day(result.trades, calendar)],
        "all_days": {"sessions": len(returns), "total_return": compounded_return(returns)},
        "without_best": [asdict(w) for w in without_best(returns)],
    }


def _n(x: float | None, spec: str) -> str:
    return "n/a" if x is None else format(x, spec)


def headline(p: PerTrade) -> str:
    """The win rate, never without what it hides (P03)."""
    return (f"win rate {_n(p.win_rate, '.1%')}, expectancy ${_n(p.expectancy, ',.2f')} per trade, "
            f"win/loss ratio {_n(p.win_loss_ratio, '.2f')}")  # fmt: skip
