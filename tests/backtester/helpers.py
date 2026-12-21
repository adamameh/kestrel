"""Synthetic bars, calendars, specs and cost models for Phase 4A tests (no lake I/O)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from kestrel_backtester.costs import CostModel
from kestrel_backtester.engine import BacktestConfig, BacktestResult, run_backtest
from kestrel_core.adjust import CorporateAction
from kestrel_core.bars import Bar
from kestrel_core.market_calendar import EXCHANGE_TZ, MarketCalendar, SessionSpec
from kestrel_core.market_calendar import StaticCalendarSource as Src
from kestrel_core.risk import RiskBucketConfig
from kestrel_core.strategy_spec import StrategySpec

D = Decimal
DAY1, DAY2, DAY3 = date(2024, 3, 4), date(2024, 3, 5), date(2024, 3, 6)
OPEN, CLOSE = time(9, 30), time(10, 0)  # 30-minute test sessions keep fixtures small


def et(d: date, hh: int, mm: int) -> datetime:
    return datetime.combine(d, time(hh, mm), tzinfo=EXCHANGE_TZ).astimezone(UTC)


def bar(  # noqa: PLR0913 - test builder with defaults
    ts: datetime,
    o: str | float | Decimal,
    h: str | float | Decimal | None = None,
    lo: str | float | Decimal | None = None,
    c: str | float | Decimal | None = None,
    *,
    symbol: str = "QQQ",
    volume: int = 1000,
    trades: int = 100,
    minutes: int = 1,
) -> Bar:
    op = D(str(o))
    cl = D(str(c)) if c is not None else op
    hi = D(str(h)) if h is not None else max(op, cl)
    low = D(str(lo)) if lo is not None else min(op, cl)
    return Bar(symbol, ts, minutes, op, hi, low, cl, volume, trades, (hi + low + cl) / 3)


def flat_session(
    d: date, price: str | float = 100, *, symbol: str = "QQQ", minutes: int = 30
) -> list[Bar]:
    start = et(d, OPEN.hour, OPEN.minute)
    return [bar(start + timedelta(minutes=i), price, symbol=symbol) for i in range(minutes)]


def session_from_closes(
    d: date, closes: Sequence[str | float], *, symbol: str = "QQQ"
) -> list[Bar]:
    """Bar i opens at close i-1 (first opens at its close), high/low span both."""
    start = et(d, OPEN.hour, OPEN.minute)
    out, prev = [], D(str(closes[0]))
    for i, c in enumerate(closes):
        cl = D(str(c))
        out.append(bar(start + timedelta(minutes=i), prev, c=cl, symbol=symbol))
        prev = cl
    return out


def calendar(
    days: Iterable[date] = (DAY1, DAY2, DAY3),
    *,
    close: time = CLOSE,
    lead_minutes: int = 5,
) -> MarketCalendar:
    ds = sorted(days)
    src = Src(ds[0] - timedelta(days=10), ds[-1] + timedelta(days=10),
              [SessionSpec(d, OPEN, close) for d in ds])  # fmt: skip
    return MarketCalendar(src, flatten_lead=timedelta(minutes=lead_minutes))


HYP = {
    "counterparty": "Fixture counterparty for tests; not a real hypothesis.",
    "why_persists": "Fixture only; exists to exercise the schema and engine.",
}


def spec(**over: Any) -> StrategySpec:
    data: dict[str, Any] = {
        "strategy_id": "fixture-breakout",
        "family_id": "fixture-family",
        "hypothesis": HYP,
        "universe": ["QQQ"],
        "bar_minutes": 1,
        "direction": "long",
        "entry": {"all_of": [{"left": {"kind": "price"}, "op": "gt",
                              "right": {"kind": "rolling_high", "period": 3}}]},
        "stop": {"kind": "percent", "pct": "1"},
        "risk_fraction": "0.01",
    }  # fmt: skip
    data.update(over)
    return StrategySpec.model_validate(data)


def zero_costs(symbols: Iterable[str] = ("QQQ",), **stale: Any) -> CostModel:
    z = {"commission_bps": "0", "half_spread_bps": "0", "slippage_bps": "0", "sell_fee_bps": "0"}
    st = {"thin_trades_1m": 0,
          "thin_trades_5m": 0, "thin_multiplier": "1", "gap_multiplier": "1"}  # fmt: skip
    st.update(stale)
    return CostModel.model_validate({"symbols": dict.fromkeys(symbols, z), "stale": st})


def explicit_costs(symbols: Iterable[str] = ("QQQ",), **stale: Any) -> CostModel:
    """Explicit test values (owner: tests never use the proposed production file)."""
    c = {"commission_bps": "1", "half_spread_bps": "2", "slippage_bps": "3", "sell_fee_bps": "1"}
    st = {"thin_trades_1m": 20,
          "thin_trades_5m": 60, "thin_multiplier": "2", "gap_multiplier": "2"}  # fmt: skip
    st.update(stale)
    return CostModel.model_validate({"symbols": dict.fromkeys(symbols, c), "stale": st})


def risk(symbols: Iterable[str] = ("QQQ",)) -> RiskBucketConfig:
    return RiskBucketConfig(
        symbol_buckets=dict.fromkeys(symbols, "bk"),
        bucket_cap_fractions={"bk": D("0.05")},
        portfolio_cap_fraction=D("0.05"),
    )


def run(  # noqa: PLR0913 - test wrapper with defaults
    s: StrategySpec,
    bars: dict[str, list[Bar]],
    *,
    costs: CostModel | None = None,
    actions: Sequence[CorporateAction] = (),
    cal: MarketCalendar | None = None,
    stress: int = 1,
    equity: str = "100000",
) -> BacktestResult:
    return run_backtest(
        s,
        bars_1m=bars,
        actions=actions,
        calendar=cal or calendar(),
        costs=costs or zero_costs(s.universe),
        config=BacktestConfig(starting_equity=D(equity), risk=risk(s.universe)),
        stress=stress,
        git_sha="test-sha",
    )
