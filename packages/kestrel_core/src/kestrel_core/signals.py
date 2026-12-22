"""Deterministic signal engine: one code path for the backtester and the executor.

``SignalEngine`` turns COMPLETED bars of one symbol into decisions for one
``StrategySpec``. The backtester feeds it historical bars; the Phase 8 executor
will feed it live bars. Neither has strategy logic of its own (hard rule 5).

No lookahead (hard rule 6):

* ``on_bar(bar)`` is called once per bar, after the bar completed, in time order.
  The decision uses that bar and earlier ones only; there is no API that accepts a
  later bar. Fills are the caller's job and happen at the NEXT bar's open.
* At each session start the engine rebuilds its indicators from the last
  ``spec.warmup_bars`` raw bars, point-in-time adjusted as of that session's date
  (``kestrel_core.adjust``). The state at the open depends only on that window, so
  an executor started with the same history makes the same decisions (replay
  parity), and an action dated after the session can never reach it.
* Session VWAP and crossover memory start fresh each session.

Indicator values are floats (they are only compared); prices that reach orders
(signal close, stop, target) stay ``Decimal`` on the raw scale.

``entry_override`` (Phase 4C, validation only): random-entry null strategies
replace the spec's entry condition with a callable while keeping every other
decision (entry window, daily entry limit, stop, target, exits) in this one code
path. Only ``kestrel_backtester.engine`` may pass it, and only when the validation
harness asks (static guard). The executor builds engines through
``kestrel_executor.signal_path``, which refuses any engine that has one.
"""

from __future__ import annotations

import operator
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from enum import StrEnum
from typing import Final, Protocol

from kestrel_core.adjust import CorporateAction, pit_adjust
from kestrel_core.bars import Bar, BarError
from kestrel_core.domain_types import Direction, ensure_utc
from kestrel_core.errors import SizingError
from kestrel_core.market_calendar import MarketCalendar
from kestrel_core.risk import RiskBook, RiskDecision
from kestrel_core.sizing import BindingCap, SizingConstraints, size_position
from kestrel_core.strategy_spec import (
    DAILY_KINDS,
    Atr,
    AtrStop,
    Comparison,
    Condition,
    Const,
    DailyIndicator,
    Ema,
    ExpectedRangeLower,
    ExpectedRangeUpper,
    GarchVol,
    Indicator,
    MinutesSinceOpen,
    MinutesToClose,
    Op,
    PercentStop,
    Price,
    PriceField,
    Ret,
    RollingHigh,
    RollingLow,
    Sma,
    StrategySpec,
    VwapDist,
)

__all__ = [
    "DailyValues",
    "EntryOverride",
    "EntrySizing",
    "ExitReason",
    "PositionView",
    "SessionInfo",
    "Signal",
    "SignalAction",
    "SignalEngine",
    "entry_window_block",
    "size_entry",
]

# Validation-only replacement for the spec's entry condition (random-entry nulls).
EntryOverride = Callable[[Bar], bool]

_CENT: Final = Decimal("0.01")
_SIMPLE_OPS: Final[dict[Op, Callable[[float, float], bool]]] = {
    Op.GT: operator.gt,
    Op.GE: operator.ge,
    Op.LT: operator.lt,
    Op.LE: operator.le,
}


@dataclass(frozen=True)
class SessionInfo:
    day: date
    open_utc: datetime
    close_utc: datetime
    flatten_start_utc: datetime  # positions are exited from here on (EOD flatten)

    def __post_init__(self) -> None:
        for t in (self.open_utc, self.close_utc, self.flatten_start_utc):
            ensure_utc(t)
        if not self.open_utc <= self.flatten_start_utc <= self.close_utc:
            raise ValueError("flatten start must be inside the session")

    @classmethod
    def from_calendar(cls, calendar: MarketCalendar, day: date) -> SessionInfo | None:
        s = calendar.session_on(day)
        w = calendar.flatten_window(day)
        if s is None or w is None:
            return None
        return cls(
            day=day, open_utc=s.open_utc, close_utc=s.close_utc, flatten_start_utc=w.start_utc
        )


class SignalAction(StrEnum):
    HOLD = "hold"
    ENTER = "enter"
    EXIT = "exit"


class ExitReason(StrEnum):
    RULE = "rule_exit"
    TIME = "time_exit"
    EOD = "eod_flatten"
    STOP = "stop"
    STOP_GAP = "stop_gap"
    TARGET = "target"
    EOD_FORCED = "eod_forced"  # second EOD trigger: still open at the last bar


@dataclass(frozen=True)
class PositionView:
    direction: Direction
    bars_held: int  # completed bars since the entry fill, entry bar included


@dataclass(frozen=True)
class Signal:
    symbol: str
    bar_ts: datetime
    decided_at: datetime  # == bar end; an order may not fill before the next bar
    action: SignalAction
    direction: Direction
    signal_price: Decimal  # raw close of the signal bar
    stop_price: Decimal | None = None
    target_price: Decimal | None = None
    exit_reason: ExitReason | None = None
    note: str | None = None  # why an entry condition did not become an ENTER


@dataclass(frozen=True)
class DailyValues:
    """One session's model values, known before its open. None = not defined yet."""

    prev_close: float | None = None  # restated for actions going ex this session
    range_vol: float | None = None  # 20-session volatility, a fraction
    garch_vol: float | None = None  # a fraction


# ------------------------------------------------------------------ features


class _Feature(Protocol):
    def update(self, bar: Bar) -> None: ...
    def value(self) -> float | None: ...


def _field(bar: Bar, f: PriceField) -> float:
    return float(getattr(bar, f.value))


class _PriceF:
    def __init__(self, f: PriceField) -> None:
        self._f = f
        self._v: float | None = None

    def update(self, bar: Bar) -> None:
        self._v = _field(bar, self._f)

    def value(self) -> float | None:
        return self._v


class _SmaF:
    def __init__(self, period: int, f: PriceField) -> None:
        self._p, self._f = period, f
        self._buf: deque[float] = deque()
        self._sum = 0.0

    def update(self, bar: Bar) -> None:
        x = _field(bar, self._f)
        self._buf.append(x)
        self._sum += x
        if len(self._buf) > self._p:
            self._sum -= self._buf.popleft()

    def value(self) -> float | None:
        return self._sum / self._p if len(self._buf) == self._p else None


class _EmaF:
    def __init__(self, period: int, f: PriceField) -> None:
        self._p, self._f = period, f
        self._a = 2.0 / (period + 1)
        self._ema: float | None = None
        self._n = 0

    def update(self, bar: Bar) -> None:
        x = _field(bar, self._f)
        self._ema = x if self._ema is None else self._a * x + (1 - self._a) * self._ema
        self._n += 1

    def value(self) -> float | None:
        return self._ema if self._n >= self._p else None


class _RetF:
    def __init__(self, period: int) -> None:
        self._buf: deque[float] = deque(maxlen=period + 1)

    def update(self, bar: Bar) -> None:
        self._buf.append(float(bar.close))

    def value(self) -> float | None:
        if len(self._buf) < (self._buf.maxlen or 0):
            return None
        return self._buf[-1] / self._buf[0] - 1


class _ExtremeF:
    """Max high (or min low) of the ``period`` bars before the latest one."""

    def __init__(self, period: int, *, high: bool) -> None:
        self._p, self._high = period, high
        self._q: deque[tuple[int, float]] = deque()  # monotonic
        self._i = 0
        self._v: float | None = None

    def update(self, bar: Bar) -> None:
        while self._q and self._q[0][0] < self._i - self._p:
            self._q.popleft()
        self._v = self._q[0][1] if self._i >= self._p else None
        x = float(bar.high if self._high else bar.low)
        while self._q and (self._q[-1][1] <= x if self._high else self._q[-1][1] >= x):
            self._q.pop()
        self._q.append((self._i, x))
        self._i += 1

    def value(self) -> float | None:
        return self._v


class _AtrF:
    def __init__(self, period: int) -> None:
        self._p = period
        self._prev: float | None = None
        self._buf: deque[float] = deque()
        self._sum = 0.0

    def update(self, bar: Bar) -> None:
        h, lo, c = float(bar.high), float(bar.low), float(bar.close)
        if self._prev is not None:
            tr = max(h - lo, abs(h - self._prev), abs(lo - self._prev))
            self._buf.append(tr)
            self._sum += tr
            if len(self._buf) > self._p:
                self._sum -= self._buf.popleft()
        self._prev = c

    def value(self) -> float | None:
        return self._sum / self._p if len(self._buf) == self._p else None


class _VwapDistF:
    """Session-only; the engine does not feed it warm-up bars."""

    def __init__(self) -> None:
        self._pv = 0.0
        self._v = 0
        self._close: float | None = None

    def update(self, bar: Bar) -> None:
        px = bar.vwap if bar.vwap is not None else (bar.high + bar.low + bar.close) / 3
        self._pv += float(px) * bar.volume
        self._v += bar.volume
        self._close = float(bar.close)

    def value(self) -> float | None:
        if self._v == 0 or self._close is None:
            return None
        return self._close / (self._pv / self._v) - 1


def _make(ind: Indicator) -> _Feature | None:  # noqa: PLR0911 - one return per kind
    """A stateful feature, or None for session-clock indicators (no state)."""
    if isinstance(ind, Price):
        return _PriceF(ind.field)
    if isinstance(ind, Sma):
        return _SmaF(ind.period, ind.field)
    if isinstance(ind, Ema):
        return _EmaF(ind.period, ind.field)
    if isinstance(ind, Ret):
        return _RetF(ind.period)
    if isinstance(ind, RollingHigh | RollingLow):
        return _ExtremeF(ind.period, high=isinstance(ind, RollingHigh))
    if isinstance(ind, Atr):
        return _AtrF(ind.period)
    if isinstance(ind, VwapDist):
        return _VwapDistF()
    return None


# ------------------------------------------------------------------ engine


class SignalEngine:
    """Decisions for one (spec, symbol). Not thread-safe; one engine per stream."""

    def __init__(
        self,
        spec: StrategySpec,
        symbol: str,
        actions: Sequence[CorporateAction] = (),
        *,
        entry_override: EntryOverride | None = None,
        daily: Mapping[date, DailyValues] | None = None,
    ) -> None:
        if symbol not in spec.universe:
            raise ValueError(f"{symbol} is not in the spec universe")
        if spec.uses_daily and daily is None:
            raise ValueError("this spec uses daily model values and none were supplied")
        self._daily = daily or {}
        self._today = DailyValues()
        self._spec = spec
        self._symbol = symbol
        self._actions = tuple(a for a in actions if a.symbol == symbol)
        self._history: deque[Bar] = deque(maxlen=spec.warmup_bars)
        self._session: SessionInfo | None = None
        self._features: dict[Indicator, _Feature] = {}
        self._prev: dict[tuple[str, int], tuple[float | None, float | None]] = {}
        self._entries_today = 0
        self._last_ts: datetime | None = None
        self._entry_override = entry_override

    @property
    def symbol(self) -> str:
        return self._symbol

    @property
    def has_entry_override(self) -> bool:
        """True only for validation null runs; the executor refuses such engines."""
        return self._entry_override is not None

    def seed(self, bars: Sequence[Bar]) -> None:
        """Load raw history (oldest first) without deciding anything. Live startup."""
        for b in bars:
            self._accept(b)
            self._history.append(b)

    def reset_history(self) -> None:
        """Forget warm-up history (a session of data is missing: do not bridge it)."""
        self._history.clear()

    def start_session(self, session: SessionInfo) -> None:
        if self._history and self._history[-1].day >= session.day:
            raise BarError("history reaches into or past the new session")
        self._session = session
        self._today = self._daily.get(session.day, DailyValues())  # absent: rules are false
        self._entries_today = 0
        self._prev = {}
        self._features = {}
        for ind in self._spec.operands():
            if isinstance(ind, (Const, *DAILY_KINDS)) or ind in self._features:
                continue
            f = _make(ind)
            if f is not None:
                self._features[ind] = f
        for b in pit_adjust(list(self._history), self._actions, session.day):
            for ind, f in self._features.items():
                if not isinstance(ind, VwapDist):
                    f.update(b)

    def _accept(self, bar: Bar) -> None:
        if bar.symbol != self._symbol:
            raise BarError(f"bar for {bar.symbol} sent to the {self._symbol} engine")
        if bar.minutes != self._spec.bar_minutes:
            raise BarError(f"{bar.minutes}m bar sent to a {self._spec.bar_minutes}m strategy")
        if self._last_ts is not None and bar.ts <= self._last_ts:
            raise BarError("bars out of order")
        self._last_ts = bar.ts

    # -------------------------------------------------------------- evaluation
    def _value(self, ind: Indicator | Const, bar: Bar, s: SessionInfo) -> float | None:
        if isinstance(ind, Const):
            return ind.value
        if isinstance(ind, MinutesSinceOpen):
            return (bar.end - s.open_utc) / timedelta(minutes=1)
        if isinstance(ind, MinutesToClose):
            return (s.close_utc - bar.end) / timedelta(minutes=1)
        if isinstance(ind, GarchVol | ExpectedRangeUpper | ExpectedRangeLower):
            return self._daily_value(ind)
        return self._features[ind].value()

    def _daily_value(self, ind: DailyIndicator) -> float | None:
        if isinstance(ind, GarchVol):
            return self._today.garch_vol
        c, v = self._today.prev_close, self._today.range_vol
        if c is None or v is None:
            return None
        sign = 1 if isinstance(ind, ExpectedRangeUpper) else -1
        return c * (1 + sign * ind.multiple * v)

    def _compare(self, key: tuple[str, int], c: Comparison, bar: Bar, s: SessionInfo) -> bool:
        lv, rv = self._value(c.left, bar, s), self._value(c.right, bar, s)
        prev = self._prev.get(key)
        self._prev[key] = (lv, rv)
        if lv is None or rv is None:
            return False
        simple = _SIMPLE_OPS.get(c.op)
        if simple is not None:
            return simple(lv, rv)
        if prev is None or prev[0] is None or prev[1] is None:
            return False
        if c.op is Op.CROSSES_ABOVE:
            return prev[0] <= prev[1] and lv > rv
        return prev[0] >= prev[1] and lv < rv

    def _holds(self, name: str, cond: Condition | None, bar: Bar, s: SessionInfo) -> bool:
        if cond is None:
            return False
        # Evaluate every comparison (no short-circuit) so crossover memory stays exact.
        results = [self._compare((name, i), c, bar, s) for i, c in enumerate(cond.all_of)]
        return all(results)

    def _stop_target(self, close: Decimal) -> tuple[Decimal | None, Decimal | None]:
        spec = self._spec
        long = spec.direction is Direction.LONG
        if isinstance(spec.stop, AtrStop):
            atr = self._features[Atr(period=spec.stop.period)].value()
            if atr is None or atr <= 0:
                return None, None
            dist = Decimal(repr(atr)) * spec.stop.multiple
        else:
            assert isinstance(spec.stop, PercentStop)  # noqa: S101 - closed union
            dist = close * spec.stop.pct / 100
        raw = close - dist if long else close + dist
        stop = raw.quantize(_CENT, rounding=ROUND_FLOOR if long else ROUND_CEILING)
        if stop <= 0 or stop == close:
            return None, None
        target = None
        if spec.target is not None:
            r = abs(close - stop) * spec.target.r_multiple
            t = close + r if long else close - r
            target = t.quantize(_CENT, rounding=ROUND_CEILING if long else ROUND_FLOOR)
            if target <= 0:
                return None, None
        return stop, target

    def _exit_reason(
        self, bar: Bar, s: SessionInfo, position: PositionView, *, exit_ok: bool
    ) -> ExitReason | None:
        if bar.end >= s.flatten_start_utc:
            return ExitReason.EOD
        if exit_ok:
            return ExitReason.RULE
        limit = self._spec.max_bars_held
        if limit is not None and position.bars_held >= limit:
            return ExitReason.TIME
        return None

    def _entry_blocked(self, bar: Bar, s: SessionInfo) -> str | None:
        window = entry_window_block(self._spec, bar, s)
        if window in ("in_flatten_window", "before_entry_start", "after_entry_cutoff"):
            return window
        if self._entries_today >= self._spec.max_entries_per_day:
            return "max_entries_today"
        return window  # "stale_signal_bar" or None (order kept from Phase 4A)

    def on_bar(self, bar: Bar, position: PositionView | None) -> Signal:
        """Decide at ``bar.end`` from this bar and earlier ones. Call in time order."""
        s = self._session
        if s is None:
            raise BarError("start_session first")
        self._accept(bar)
        if bar.day != s.day or bar.ts < s.open_utc or bar.end > s.close_utc:
            raise BarError(f"bar at {bar.ts.isoformat()} is outside the current session")
        self._history.append(bar)
        for f in self._features.values():
            f.update(bar)  # today's bars are already on today's PIT basis (raw)

        spec = self._spec
        entry_ok = self._holds("entry", spec.entry, bar, s)  # always run: crossover memory
        if self._entry_override is not None:
            entry_ok = self._entry_override(bar)
        exit_ok = self._holds("exit", spec.exit, bar, s)

        def sig(
            action: SignalAction,
            *,
            stop_price: Decimal | None = None,
            target_price: Decimal | None = None,
            exit_reason: ExitReason | None = None,
            note: str | None = None,
        ) -> Signal:
            return Signal(
                symbol=self._symbol,
                bar_ts=bar.ts,
                decided_at=bar.end,
                action=action,
                direction=position.direction if position else spec.direction,
                signal_price=bar.close,
                stop_price=stop_price,
                target_price=target_price,
                exit_reason=exit_reason,
                note=note,
            )

        if position is not None:
            reason = self._exit_reason(bar, s, position, exit_ok=exit_ok)
            if reason is None:
                return sig(SignalAction.HOLD)
            return sig(SignalAction.EXIT, exit_reason=reason)
        if not entry_ok:
            return sig(SignalAction.HOLD)
        blocked = self._entry_blocked(bar, s)
        if blocked:
            return sig(SignalAction.HOLD, note=blocked)
        stop, target = self._stop_target(bar.close)
        if stop is None:
            return sig(SignalAction.HOLD, note="stop_undefined")
        self._entries_today += 1
        return sig(SignalAction.ENTER, stop_price=stop, target_price=target)


def entry_window_block(spec: StrategySpec, bar: Bar, s: SessionInfo) -> str | None:
    """Why ``bar`` could never be an entry bar for ``spec`` regardless of state
    (flatten window, entry start/cutoff, zero-volume signal bar), else None. The
    engine uses it; validation uses it to list the bars a null may enter on."""
    since_open = (bar.end - s.open_utc) / timedelta(minutes=1)
    to_close = (s.close_utc - bar.end) / timedelta(minutes=1)
    if bar.end >= s.flatten_start_utc:
        return "in_flatten_window"
    if since_open < spec.entry_start_minutes:
        return "before_entry_start"
    if spec.entry_cutoff_minutes and to_close <= spec.entry_cutoff_minutes:
        return "after_entry_cutoff"
    if bar.volume == 0:
        return "stale_signal_bar"  # no trades: the close is a carried print
    return None


# ------------------------------------------------------------------ sizing


@dataclass(frozen=True)
class EntrySizing:
    qty: int  # 0 = do not enter
    risk_per_share: Decimal
    reason: str
    binding: BindingCap | None = None


def size_entry(
    signal: Signal,
    *,
    equity: Decimal,
    risk_fraction: Decimal,
    risk_book: RiskBook,
    constraints: SizingConstraints | None = None,
) -> EntrySizing:
    """Shared sizing for an ENTER signal: risk-based size, then the risk-bucket check."""
    if signal.action is not SignalAction.ENTER or signal.stop_price is None:
        raise ValueError("size_entry takes an ENTER signal with a stop")
    try:
        r = size_position(
            equity=equity,
            risk_fraction=risk_fraction,
            entry=signal.signal_price,
            stop=signal.stop_price,
            direction=signal.direction,
            constraints=constraints,
        )
    except SizingError as e:
        return EntrySizing(0, Decimal(0), f"sizing_invalid: {e}")
    if r.qty == 0:
        return EntrySizing(0, r.risk_per_share, "sizing_zero", r.binding)
    chk = risk_book.check(
        equity=equity, symbol=signal.symbol, qty=r.qty, risk_per_share=r.risk_per_share
    )
    if chk.decision is RiskDecision.REJECT:
        return EntrySizing(0, r.risk_per_share, f"risk_{chk.reason.replace(' ', '_')}", r.binding)
    return EntrySizing(chk.qty, r.risk_per_share, chk.decision.value, r.binding)
