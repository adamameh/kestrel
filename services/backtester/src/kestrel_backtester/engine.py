"""Event-driven intraday backtester.

All strategy decisions come from ``kestrel_core.signals.SignalEngine`` and all
sizing from ``kestrel_core.signals.size_entry`` (one code path with the executor).
This module only simulates the market around them:

Per timestamp: steps 1-2 for every symbol, then step 3 for every symbol, so all
decisions at a bar end see the same portfolio state. A calendar session with no
bars for a symbol resets its indicator history (event missing_session).

1. At the bar OPEN, fill what was decided at the previous bar's close:
   * a pending exit fills at the open (never cancelled; later bar = gap multiplier);
   * a pending entry fills at the open only if this bar is the one right after the
     signal bar; otherwise it is cancelled (one-bar time-in-force). A thin fill
     bar costs more but never cancels (its trade count is future data at the open).
2. Inside the bar, for an open position (including one filled at this open):
   * stop: if the open is at/through the stop, fill at the open (gap-through);
     else if the low/high touches it, fill at the stop. Market impact on top.
   * target (only if the stop did not fire; the stop wins a same-bar tie): limit
     fill at a better open, or at the target if the bar trades through it.
3. At the bar CLOSE the engine decides (entry / exit / hold). Nothing decided here
   can fill before step 1 of the next bar.
4. Session end: a pending exit with no later bar fills at the last bar's close
   with the gap multiplier; a
   position still open is force-closed at the last close (second EOD trigger,
   logged as an alarm event); a pending entry is cancelled. Nothing is held
   overnight, so dividends never accrue (asserted).

Equity for sizing is realized (cash) equity. Buying power = equity x leverage
minus the notional of open positions and pending entries.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from kestrel_backtester.costs import STRESS_LEVELS, CostModel, fees, market_fill
from kestrel_backtester.record import RunStamp, config_hash, data_hash
from kestrel_core.adjust import CorporateAction
from kestrel_core.bars import Bar, BarError, resample
from kestrel_core.domain_types import Direction
from kestrel_core.market_calendar import MarketCalendar, Session
from kestrel_core.risk import RiskBook, RiskBucketConfig
from kestrel_core.signals import (
    DailyValues,
    EntryOverride,
    ExitReason,
    PositionView,
    SessionInfo,
    Signal,
    SignalAction,
    SignalEngine,
    size_entry,
)
from kestrel_core.sizing import SizingConstraints
from kestrel_core.strategy_spec import StrategySpec
from kestrel_core.trades import OrderSide, PaperTrade
from kestrel_models.base import library_versions
from kestrel_models.indicators import POLICY, daily_values

__all__ = ["BacktestConfig", "BacktestEvent", "BacktestResult", "run_backtest"]


@dataclass(frozen=True)
class BacktestConfig:
    starting_equity: Decimal
    risk: RiskBucketConfig
    max_gross_leverage: Decimal = Decimal(1)

    def __post_init__(self) -> None:
        if self.starting_equity <= 0:
            raise ValueError("starting_equity must be > 0")
        if not Decimal(0) < self.max_gross_leverage <= Decimal(4):
            raise ValueError("max_gross_leverage must be in (0, 4]")

    def as_json(self) -> dict[str, Any]:
        return {
            "starting_equity": str(self.starting_equity),
            "max_gross_leverage": str(self.max_gross_leverage),
            "risk": self.risk.model_dump(mode="json"),
        }


@dataclass(frozen=True)
class BacktestEvent:
    ts: datetime
    symbol: str
    kind: str
    detail: str = ""


@dataclass(frozen=True)
class BacktestResult:
    strategy_id: str
    stress: int
    stamp: RunStamp
    starting_equity: Decimal
    ending_equity: Decimal
    trades: tuple[PaperTrade, ...]
    events: tuple[BacktestEvent, ...]
    counters: Mapping[str, int]

    def to_json(self) -> str:
        """Deterministic JSON: same inputs give byte-identical output."""
        body = {
            "strategy_id": self.strategy_id,
            "stress": self.stress,
            "stamp": self.stamp.as_json(),
            "starting_equity": str(self.starting_equity),
            "ending_equity": str(self.ending_equity),
            "trades": [t.model_dump(mode="json") for t in self.trades],
            "events": [
                {"ts": e.ts.isoformat(), "symbol": e.symbol, "kind": e.kind, "detail": e.detail}
                for e in self.events
            ],
            "counters": dict(sorted(self.counters.items())),
        }
        return json.dumps(body, sort_keys=True, indent=1)


@dataclass
class _Position:
    direction: Direction
    qty: int
    entry_fill: Decimal
    entry_ts: datetime
    signal_entry_price: Decimal
    stop: Decimal
    target: Decimal | None
    entry_fees: Decimal
    bars_held: int = 0


@dataclass
class _State:
    position: _Position | None = None
    pending_entry: tuple[Signal, int] | None = None
    pending_exit: Signal | None = None
    last_bar: Bar | None = None


def _side(direction: Direction, *, entering: bool) -> OrderSide:
    long = direction is Direction.LONG
    return OrderSide.BUY if long == entering else OrderSide.SELL


@dataclass
class _Sim:
    spec: StrategySpec
    costs: CostModel
    cfg: BacktestConfig
    stress: int
    cash: Decimal
    book: RiskBook
    trades: list[PaperTrade] = field(default_factory=list)
    events: list[BacktestEvent] = field(default_factory=list)
    counters: dict[str, int] = field(default_factory=dict)

    def event(self, bar_ts: datetime, symbol: str, kind: str, detail: str = "") -> None:
        self.events.append(BacktestEvent(bar_ts, symbol, kind, detail))

    # ---------------------------------------------------------------- fills
    def open_position(self, st: _State, bar: Bar, sig: Signal, qty: int) -> None:
        assert sig.stop_price is not None  # noqa: S101 - ENTER signals carry a stop
        c = self.costs.for_symbol(bar.symbol)
        side = _side(sig.direction, entering=True)
        px = market_fill(
            side, bar.open, c, stress=self.stress, multiplier=self.costs.stale.multiplier(bar, None)
        )
        st.position = _Position(
            direction=sig.direction,
            qty=qty,
            entry_fill=px,
            entry_ts=bar.ts,
            signal_entry_price=sig.signal_price,
            stop=sig.stop_price,
            target=sig.target_price,
            entry_fees=fees(side, px, qty, c, stress=self.stress),
        )
        self.book.set_open_risk(bar.symbol, qty * max(Decimal(0), abs(px - sig.stop_price)))
        self.check_caps_after_fill(bar)

    def check_caps_after_fill(self, bar: Bar) -> None:
        """A fill away from the signal price can push open risk past a cap (gap risk
        that sizing cannot see). It is logged, never hidden."""
        cfg = self.cfg.risk
        bucket = self.book.bucket_of(bar.symbol)
        if bucket is None:  # pragma: no cover - size_entry rejects unmapped symbols
            return
        over_bucket = (
            self.book.bucket_open_risk(bucket) > self.cash * cfg.bucket_cap_fractions[bucket]
        )
        over_port = self.book.total_open_risk() > self.cash * cfg.portfolio_cap_fraction
        if over_bucket or over_port:
            self.event(bar.ts, bar.symbol, "risk_cap_exceeded_on_fill",
                       "bucket" if over_bucket else "portfolio")  # fmt: skip

    def close_position(  # noqa: PLR0913 - keyword-only description of one exit
        self,
        st: _State,
        bar: Bar,
        *,
        price: Decimal,
        reason: ExitReason,
        signal_exit_price: Decimal | None,
        exit_ts: datetime,
    ) -> None:
        p = st.position
        assert p is not None  # noqa: S101
        c = self.costs.for_symbol(bar.symbol)
        exit_fee = fees(_side(p.direction, entering=False), price, p.qty, c, stress=self.stress)
        trade = PaperTrade(
            trade_id=f"{self.spec.strategy_id}:{bar.symbol}:{p.entry_ts:%Y%m%dT%H%M}",
            strategy_id=self.spec.strategy_id,
            symbol=bar.symbol,
            direction=p.direction,
            qty=p.qty,
            signal_entry_price=p.signal_entry_price,
            entry_fill_price=p.entry_fill,
            entry_ts=p.entry_ts,
            signal_exit_price=signal_exit_price,
            exit_fill_price=price,
            exit_ts=exit_ts,
            fees=p.entry_fees + exit_fee,
            dividend_cash=Decimal(0),  # intraday: never held over an ex-date
            exit_reason=reason.value,
        )
        self.trades.append(trade)
        self.cash += trade.net_pnl
        self.book.close(bar.symbol)
        st.position = None

    def market_exit(self, st: _State, bar: Bar, ref: Decimal, expected: datetime | None) -> Decimal:
        p = st.position
        assert p is not None  # noqa: S101
        mult = self.costs.stale.multiplier(bar, expected)
        side = _side(p.direction, entering=False)
        return market_fill(
            side, ref, self.costs.for_symbol(bar.symbol), stress=self.stress, multiplier=mult
        )

    # ---------------------------------------------------------------- steps
    def at_open(self, st: _State, bar: Bar) -> bool:
        """Fill pending orders at ``bar.open``. Returns True if an entry filled here."""
        if st.pending_exit is not None:
            ps = st.pending_exit
            st.pending_exit = None
            assert ps.exit_reason is not None  # noqa: S101
            px = self.market_exit(st, bar, bar.open, ps.decided_at)
            self.close_position(
                st, bar, price=px, reason=ps.exit_reason, signal_exit_price=ps.signal_price,
                exit_ts=bar.ts,
            )  # fmt: skip
        if st.pending_entry is None:
            return False
        sig, qty = st.pending_entry
        st.pending_entry = None
        if bar.ts != sig.decided_at:
            self.book.close(bar.symbol)
            self.event(bar.ts, bar.symbol, "entry_cancelled", "no_next_bar")
            return False
        self.open_position(st, bar, sig, qty)
        return True

    def intrabar(self, st: _State, bar: Bar, *, just_opened: bool) -> None:
        p = st.position
        if p is None:
            return
        long = p.direction is Direction.LONG
        gap = bar.open <= p.stop if long else bar.open >= p.stop
        touched = bar.low <= p.stop if long else bar.high >= p.stop
        expected = None if just_opened or st.last_bar is None else st.last_bar.end
        if gap or touched:
            ref = bar.open if gap else p.stop
            px = self.market_exit(st, bar, ref, expected)
            reason = ExitReason.STOP_GAP if gap else ExitReason.STOP
            if gap:
                self.event(bar.ts, bar.symbol, "stop_gap_through", f"open {bar.open} stop {p.stop}")
            self.close_position(
                st, bar, price=px, reason=reason, signal_exit_price=p.stop, exit_ts=bar.ts
            )
            return
        if p.target is None:
            return
        better_open = bar.open >= p.target if long else bar.open <= p.target
        through = bar.high > p.target if long else bar.low < p.target
        if better_open and not just_opened:
            px = bar.open
        elif through:
            px = p.target
        else:
            return
        self.close_position(
            st, bar, price=px, reason=ExitReason.TARGET, signal_exit_price=p.target, exit_ts=bar.ts
        )

    def open_notional(self, states: Mapping[str, _State]) -> Decimal:
        total = Decimal(0)
        for s in states.values():
            if s.position is not None:
                total += s.position.entry_fill * s.position.qty
            if s.pending_entry is not None:
                total += s.pending_entry[0].signal_price * s.pending_entry[1]
        return total

    def on_signal(self, st: _State, bar: Bar, sig: Signal, states: Mapping[str, _State]) -> None:
        if sig.action is SignalAction.EXIT:
            if st.position is not None and st.pending_exit is None:
                st.pending_exit = sig
            return
        if sig.action is not SignalAction.ENTER:
            if sig.note is not None:  # counted, not logged per bar (can fire every bar)
                key = f"entry_blocked:{sig.note}"
                self.counters[key] = self.counters.get(key, 0) + 1
            return
        if st.position is not None or st.pending_entry is not None:
            return  # unreachable: the engine only enters when told it is flat
        room = self.cash * self.cfg.max_gross_leverage - self.open_notional(states)
        sz = size_entry(
            sig,
            equity=self.cash,
            risk_fraction=self.spec.risk_fraction,
            risk_book=self.book,
            constraints=SizingConstraints(buying_power=max(Decimal(0), room)),
        )
        if sz.qty == 0:
            self.event(bar.ts, bar.symbol, "entry_rejected", sz.reason)
            return
        self.book.set_open_risk(bar.symbol, sz.qty * sz.risk_per_share)
        st.pending_entry = (sig, sz.qty)

    def end_session(self, st: _State, symbol: str) -> None:
        last = st.last_bar
        if st.pending_entry is not None:
            st.pending_entry = None
            self.book.close(symbol)
            if last is not None:
                self.event(last.end, symbol, "entry_cancelled", "session_end")
        if last is None:
            return
        if st.pending_exit is not None and st.position is not None:
            ps = st.pending_exit
            assert ps.exit_reason is not None  # noqa: S101
            px = self.market_exit(st, last, last.close, ps.decided_at)  # late: gap x
            self.close_position(
                st, last, price=px, reason=ps.exit_reason, signal_exit_price=ps.signal_price,
                exit_ts=last.end,
            )  # fmt: skip
            self.event(last.end, symbol, "exit_at_last_close", ps.exit_reason.value)
        st.pending_exit = None
        if st.position is not None:
            px = self.market_exit(st, last, last.close, last.end)  # no later print: gap x
            self.event(last.end, symbol, "eod_forced_close", "position open after flatten window")
            self.close_position(
                st, last, price=px, reason=ExitReason.EOD_FORCED, signal_exit_price=last.close,
                exit_ts=last.end,
            )  # fmt: skip
        st.last_bar = None


def _sessions_by_day(
    calendar: MarketCalendar, bars: Mapping[str, Sequence[Bar]]
) -> dict[date, SessionInfo]:
    out: dict[date, SessionInfo] = {}
    for seq in bars.values():
        for b in seq:
            d = b.day
            if d in out:
                continue
            s = SessionInfo.from_calendar(calendar, d)
            if s is None:
                raise BarError(f"{b.symbol} has a bar on closed day {d.isoformat()}")
            out[d] = s
    return out


def _session_days(calendar: MarketCalendar, timeline: Mapping[date, Sequence[Bar]]) -> list[date]:
    """Every open session from the first to the last day with bars (gaps included)."""
    if not timeline:
        return []
    first, last = min(timeline), max(timeline)
    out, d = [], first
    while d <= last:
        if calendar.session_on(d) is not None:
            out.append(d)
        d += timedelta(days=1)
    return out


def _seed(  # noqa: PLR0913, PLR0917 - internal step of run_backtest
    engines: Mapping[str, SignalEngine], warm: Mapping[str, Sequence[Bar]],
    sessions: Mapping[date, SessionInfo], calendar: MarketCalendar, first: date, minutes: int,
) -> set[str]:  # fmt: skip
    """Fill each engine's history with the unbroken run of sessions just before ``first``
    (a missing session is never bridged). Returns the symbols that got any."""
    out = set()
    for sym, bars in warm.items():
        have = {b.day for b in bars}
        d, keep = first - timedelta(days=1), set()
        while have and d >= min(have):
            if calendar.session_on(d) is not None:
                if d not in have:
                    break
                keep.add(d)
            d -= timedelta(days=1)
        bounds = [(sessions[k].open_utc, sessions[k].close_utc) for k in sorted(keep)]
        used = [b for b in bars if b.day in keep]
        if used:
            engines[sym].seed(resample(used, minutes, bounds))
            out.add(sym)
    return out


def _run_bars(
    sim: _Sim,
    bars: Sequence[Bar],
    engines: Mapping[str, SignalEngine],
    states: Mapping[str, _State],
) -> None:
    """One session's bars, timestamp by timestamp: every fill in [ts, end) for every
    symbol first, then every decision at the bar end, so all decisions see the
    same portfolio state (review finding: no alphabetical-order dependence)."""
    by_ts: dict[datetime, list[Bar]] = defaultdict(list)
    for bar in bars:
        by_ts[bar.ts].append(bar)
    for ts in sorted(by_ts):
        group = sorted(by_ts[ts], key=lambda b: b.symbol)
        for bar in group:
            st = states[bar.symbol]
            just_opened = sim.at_open(st, bar)
            sim.intrabar(st, bar, just_opened=just_opened)
            if st.position is not None:
                st.position.bars_held += 1
        for bar in group:
            st = states[bar.symbol]
            view = (
                PositionView(st.position.direction, st.position.bars_held)
                if st.position is not None
                else None
            )
            sim.on_signal(st, bar, engines[bar.symbol].on_bar(bar, view), states)
            st.last_bar = bar


def run_backtest(  # noqa: PLR0912, PLR0913 - keyword-only; every input is part of the stamp
    spec: StrategySpec,
    *,
    bars_1m: Mapping[str, Sequence[Bar]],
    actions: Sequence[CorporateAction],
    calendar: MarketCalendar,
    costs: CostModel,
    config: BacktestConfig,
    stress: int,
    git_sha: str,
    entry_override: EntryOverride | None = None,
    warmup_1m: Mapping[str, Sequence[Bar]] | None = None,
) -> BacktestResult:
    """Simulate ``spec`` over raw 1m bars (resampled to the spec's bar size).

    ``warmup_1m`` (holdout evaluation only, static guard) are EARLIER bars that fill the
    indicators and nothing else: no signal, trade or return comes from them.

    ``entry_override`` replaces the spec's entry condition (random-entry nulls,
    Phase 4C); only the validation harness passes it (static guard)."""
    if stress not in STRESS_LEVELS:
        raise ValueError(f"stress must be one of {STRESS_LEVELS}")
    missing = [s for s in spec.universe if s not in bars_1m]
    if missing:
        raise ValueError(f"no bars for {missing}")
    for s in spec.universe:
        costs.for_symbol(s)  # fail before simulating, not halfway
    raw = {s: list(bars_1m[s]) for s in spec.universe}
    sessions = _sessions_by_day(calendar, raw)
    warm = {s: list((warmup_1m or {}).get(s, ())) for s in spec.universe}
    if any(warm.values()) and max(b.day for v in warm.values() for b in v) >= min(sessions):
        raise ValueError("warm-up bars must end before the first evaluated session")
    warm_sessions = _sessions_by_day(calendar, warm)
    bounds = [(s.open_utc, s.close_utc) for s in sessions.values()]
    timeline: dict[date, list[Bar]] = defaultdict(list)
    for s in spec.universe:
        for b in resample(raw[s], spec.bar_minutes, bounds):
            timeline[b.day].append(b)

    run_json = config.as_json()
    if entry_override is not None:
        # A null run must never be mistaken for the strategy's own result (review
        # finding): its config hash differs from every real run of the spec.
        run_json = {**run_json, "entry_override": "validation_null"}
    daily: dict[str, dict[date, DailyValues]] = {}
    if spec.uses_daily:
        both = sorted((warm_sessions | sessions).items())
        known = [Session(d, i.open_utc, i.close_utc) for d, i in both]
        daily = {s: daily_values(s, warm[s] + raw[s], actions, known) for s in spec.universe}
        run_json = {**run_json, "daily_values": POLICY | library_versions()}
    if any(warm.values()):
        run_json = {**run_json,
                    "warmup": data_hash(warm, actions, list(warm_sessions.values()))}  # fmt: skip
    stamp = RunStamp(
        git_sha=git_sha,
        spec_hash=spec.spec_hash(),
        config_hash=config_hash(spec, costs, run_json, stress),
        data_hash=data_hash(raw, actions, list(sessions.values())),
    )
    sim = _Sim(
        spec=spec, costs=costs, cfg=config, stress=stress, cash=config.starting_equity,
        book=RiskBook(config.risk),
    )  # fmt: skip
    engines = {
        s: SignalEngine(spec, s, actions, entry_override=entry_override, daily=daily.get(s))
        for s in spec.universe
    }
    states = {s: _State() for s in spec.universe}

    seen = _seed(engines, warm, warm_sessions, calendar, min(sessions), spec.bar_minutes)
    for day in _session_days(calendar, timeline):
        session = sessions.get(day) or SessionInfo.from_calendar(calendar, day)
        assert session is not None  # noqa: S101 - _session_days yields open days only
        present = {b.symbol for b in timeline.get(day, ())}
        for s in spec.universe:
            if states[s].position is not None:  # pragma: no cover - guarded by end_session
                raise AssertionError("position carried overnight")
            if s in seen and s not in present:
                # Fail safe: indicators must not silently span a missing session.
                engines[s].reset_history()
                sim.event(session.open_utc, s, "missing_session", "history reset")
            engines[s].start_session(session)
        seen |= present
        _run_bars(sim, timeline.get(day, ()), engines, states)
        for s in spec.universe:
            sim.end_session(states[s], s)

    return BacktestResult(
        strategy_id=spec.strategy_id,
        stress=stress,
        stamp=stamp,
        starting_equity=config.starting_equity,
        ending_equity=sim.cash,
        trades=tuple(sim.trades),
        events=tuple(sim.events),
        counters=dict(sim.counters),
    )
