"""Signal -> TradeAlert, using the same sizing and risk code the executor will use.

Deterministic and read-only: the builder reads kill switches, the calendar and the
RiskBook, and never reserves risk, submits or changes anything. Rules are checked in
a fixed order and the FIRST failing rule is the one reported on a BLOCKED alert:

1. kill switch (global or trading team; unreadable counts as set)
2. market session (calendar says closed, or the calendar cannot answer)
   (no calendar given also blocks)
3. stale signal (older than ``max_signal_age``)
4. sizing (kestrel_core.sizing.size_position; invalid input or 0 shares)
5. risk buckets (kestrel_core.risk.RiskBook.check; REJECT blocks, SHRINK reduces)

Execution mode: PAPER_AUTO is granted only when the strategy's gate record says the
Phase 4 gates passed AND the owner enabled PAPER_AUTO for that exact spec hash and
run-config hash (Phase 4D: approval ``paper_auto_enable``, single use) AND the
caller runs that same spec and run config (equity, risk buckets, leverage, costs).
Passing the gates alone only starts the paper shadow clock. Anything else (no
record, not passed, not enabled, other spec or config, reader error) runs as
ALERT_ONLY, which means no order exists.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final, Protocol

from pydantic import BaseModel, ConfigDict, Field

from kestrel_alerts.schema import (
    AlertAction,
    BlockedRule,
    CatalystFlags,
    ExecMode,
    ExitInfo,
    FillState,
    FillStatus,
    OrderSide,
    ShortText,
    SizingInfo,
    StrategyId,
    Tag,
    TradeAlert,
    TradePlan,
)
from kestrel_core.clock import Clock
from kestrel_core.domain_types import Direction, Symbol, UtcDatetime, require_decimal
from kestrel_core.errors import SizingError
from kestrel_core.kill_switch import KillSwitches
from kestrel_core.market_calendar import MarketCalendar
from kestrel_core.risk import RiskBook, RiskDecision
from kestrel_core.sizing import SizingConstraints, size_position

__all__ = [
    "TRADING_TEAM",
    "AccountView",
    "EntrySignal",
    "ExitSignal",
    "GateReader",
    "GateRecord",
    "SizingPolicy",
    "build_entry_alert",
    "build_exit_alert",
    "resolve_exec_mode",
    "with_fill",
    "with_submitted",
]

TRADING_TEAM: Final = "trading"
_PCT: Final = Decimal(100)
_CENT: Final = Decimal("0.01")


class EntrySignal(BaseModel):
    """A strategy's entry decision on the last COMPLETED bar (fixtures until Phase 8)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    strategy_id: StrategyId
    symbol: Symbol
    direction: Direction
    signal_ts: UtcDatetime  # close time of the completed bar the signal used
    entry_trigger: ShortText
    entry_price: Decimal = Field(gt=0)
    stop_price: Decimal = Field(gt=0)
    target_price: Decimal | None = Field(default=None, gt=0)
    exit_rule: ShortText
    invalidation: ShortText
    regime: Tag | None = None


class ExitSignal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    strategy_id: StrategyId
    symbol: Symbol
    direction: Direction  # of the open position
    shares: int = Field(gt=0)
    reason: ShortText
    signal_price: Decimal = Field(gt=0)
    signal_ts: UtcDatetime
    entry_fill_price: Decimal | None = Field(default=None, gt=0)
    regime: Tag | None = None


@dataclass(frozen=True)
class AccountView:
    equity: Decimal
    buying_power: Decimal | None = None


@dataclass(frozen=True)
class SizingPolicy:
    risk_fraction: Decimal
    max_notional: Decimal | None = None
    max_signal_age: timedelta = timedelta(minutes=2)


class GateRecord(BaseModel):
    """Read-only view of a strategy's Phase 4 gate result (written by governance only:
    kestrel_validation.gates.gate_status gives the fields of the same names)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    strategy_id: StrategyId
    spec_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    run_config_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    harness_passed: bool
    paper_auto_enabled: bool = False  # owner approval consumed for THIS spec hash


class GateReader(Protocol):
    def get(self, strategy_id: str) -> GateRecord | None: ...


def resolve_exec_mode(  # noqa: PLR0911 - one return per refusal reason
    strategy_id: str,
    requested: ExecMode,
    gates: GateReader | None,
    spec_hash: str | None = None,
    run_config_hash: str | None = None,
) -> tuple[ExecMode, str | None]:
    """Return the granted mode and, if downgraded, why. Fails closed to ALERT_ONLY.
    ``spec_hash`` and ``run_config_hash`` (kestrel_core.run_config) describe what is
    actually running; PAPER_AUTO needs both to equal the passed, owner-enabled ones."""
    if requested is ExecMode.ALERT_ONLY:
        return ExecMode.ALERT_ONLY, None
    if gates is None:
        return ExecMode.ALERT_ONLY, "PAPER_AUTO refused: no gate reader"
    try:
        rec = gates.get(strategy_id)
    except Exception:  # noqa: BLE001 - any read failure fails closed
        return ExecMode.ALERT_ONLY, "PAPER_AUTO refused: gate record unreadable"
    if rec is None or rec.strategy_id != strategy_id or rec.harness_passed is not True:
        return ExecMode.ALERT_ONLY, "PAPER_AUTO refused: Phase 4 harness not passed"
    if spec_hash is None or rec.spec_hash != spec_hash:
        return ExecMode.ALERT_ONLY, "PAPER_AUTO refused: running spec differs from the passed spec"
    if run_config_hash is None or rec.run_config_hash != run_config_hash:
        return ExecMode.ALERT_ONLY, "PAPER_AUTO refused: run config differs from the passed one"
    if rec.paper_auto_enabled is not True:
        return ExecMode.ALERT_ONLY, "PAPER_AUTO refused: owner has not enabled PAPER_AUTO"
    return ExecMode.PAPER_AUTO, None


def _alert_id(strategy_id: str, symbol: str, ts: datetime, action: AlertAction) -> str:
    # Deterministic: the same signal always yields the same id (dedupe on delivery).
    return f"{strategy_id}:{symbol}:{ts:%Y%m%dT%H%M%SZ}:{action.value}".lower()


def _blocked(  # noqa: PLR0913 - private helper, one field per argument
    sig: EntrySignal,
    mode: ExecMode,
    now: datetime,
    rule: BlockedRule,
    detail: str,
    *,
    sizing: SizingInfo | None = None,
    catalyst: CatalystFlags | None,
    notes: tuple[str, ...],
) -> TradeAlert:
    return TradeAlert(
        alert_id=_alert_id(sig.strategy_id, sig.symbol, sig.signal_ts, AlertAction.BLOCKED),
        action=AlertAction.BLOCKED,
        symbol=sig.symbol,
        strategy_id=sig.strategy_id,
        exec_mode=mode,
        ts=now,
        plan=_plan(sig, sizing),
        invalidation=sig.invalidation,
        regime=sig.regime,
        fill=FillStatus(state=FillState.BLOCKED, blocked_rule=rule, blocked_detail=detail),
        catalyst=catalyst,
        notes=notes,
    )


def _plan(sig: EntrySignal, sizing: SizingInfo | None) -> TradePlan:
    return TradePlan(
        direction=sig.direction,
        entry_trigger=sig.entry_trigger,
        entry_price=sig.entry_price,
        stop_price=sig.stop_price,
        target_price=sig.target_price,
        exit_rule=sig.exit_rule,
        sizing=sizing,
    )


def build_entry_alert(  # noqa: PLR0911, PLR0913 - one return per rule, in order; keyword-only deps
    sig: EntrySignal,
    *,
    account: AccountView,
    policy: SizingPolicy,
    risk_book: RiskBook,
    kill_switches: KillSwitches,
    calendar: MarketCalendar | None,
    clock: Clock,
    requested_mode: ExecMode = ExecMode.ALERT_ONLY,
    gates: GateReader | None = None,
    catalyst: CatalystFlags | None = None,
    spec_hash: str | None = None,
    run_config_hash: str | None = None,
) -> TradeAlert:
    now = clock.now()
    if sig.signal_ts > now:
        raise ValueError("signal_ts is in the future: lookahead bug upstream")
    equity = require_decimal("equity", account.equity)
    mode, downgrade = resolve_exec_mode(
        sig.strategy_id, requested_mode, gates, spec_hash, run_config_hash
    )
    notes: tuple[str, ...] = (downgrade,) if downgrade else ()

    def blocked(rule: BlockedRule, detail: str, sizing: SizingInfo | None = None) -> TradeAlert:
        return _blocked(sig, mode, now, rule, detail, sizing=sizing, catalyst=catalyst, notes=notes)

    if kill_switches.is_halted(TRADING_TEAM):
        return blocked(BlockedRule.KILL_SWITCH, "global or trading kill switch set or unreadable")
    if calendar is None:  # no calendar is ambiguity: block (hard rule 8)
        return blocked(BlockedRule.MARKET_CLOSED, "no calendar: cannot confirm an open session")
    try:
        is_open = calendar.is_open(now)
    except Exception:  # noqa: BLE001 - calendar gap or error is ambiguity: block
        return blocked(BlockedRule.MARKET_CLOSED, "calendar could not confirm an open session")
    if not is_open:
        return blocked(BlockedRule.MARKET_CLOSED, "market session closed")
    if now - sig.signal_ts > policy.max_signal_age:
        return blocked(
            BlockedRule.STALE_SIGNAL,
            f"signal age {int((now - sig.signal_ts).total_seconds())}s exceeds "
            f"{int(policy.max_signal_age.total_seconds())}s",
        )
    try:
        res = size_position(
            equity=equity,
            risk_fraction=policy.risk_fraction,
            entry=sig.entry_price,
            stop=sig.stop_price,
            direction=sig.direction,
            constraints=SizingConstraints(
                max_notional=policy.max_notional, buying_power=account.buying_power
            ),
        )
    except SizingError as exc:
        return blocked(BlockedRule.SIZING_INVALID, str(exc)[:280])
    if res.qty < 1:
        return blocked(BlockedRule.SIZING_ZERO, f"0 shares; binding cap {res.binding.value}")

    check = risk_book.check(
        equity=equity, symbol=sig.symbol, qty=res.qty, risk_per_share=res.risk_per_share
    )
    if check.decision is RiskDecision.REJECT:
        rule = {
            "bucket cap": BlockedRule.RISK_BUCKET_CAP,
            "portfolio cap": BlockedRule.RISK_PORTFOLIO_CAP,
            "unmapped symbol": BlockedRule.RISK_UNMAPPED_SYMBOL,
        }.get(check.reason, BlockedRule.RISK_INVALID_INPUT)
        detail = f"{check.reason}: room ${check.room.quantize(_CENT)} (bucket {check.bucket})"
        return blocked(rule, detail)

    qty = check.qty
    notional = qty * sig.entry_price
    sizing = SizingInfo(
        shares=qty,
        notional=notional.quantize(_CENT),
        pct_equity=(notional / equity * _PCT).quantize(_CENT),
        risk_amount=(qty * res.risk_per_share).quantize(_CENT),
        binding=check.reason if check.decision is RiskDecision.SHRINK else res.binding.value,
        shrunk_by_risk_book=check.decision is RiskDecision.SHRINK,
    )
    action = AlertAction.BUY if sig.direction is Direction.LONG else AlertAction.SELL
    fill = (
        FillStatus(state=FillState.NOT_SUBMITTED)
        if mode is ExecMode.ALERT_ONLY
        else FillStatus(
            state=FillState.PAPER_PENDING,
            side=OrderSide.BUY if action is AlertAction.BUY else OrderSide.SELL,
            signal_price=sig.entry_price,
        )
    )
    return TradeAlert(
        alert_id=_alert_id(sig.strategy_id, sig.symbol, sig.signal_ts, action),
        action=action,
        symbol=sig.symbol,
        strategy_id=sig.strategy_id,
        exec_mode=mode,
        ts=now,
        plan=_plan(sig, sizing),
        invalidation=sig.invalidation,
        regime=sig.regime,
        fill=fill,
        catalyst=catalyst,
        notes=notes,
    )


def build_exit_alert(  # noqa: PLR0913 - keyword-only deps
    sig: ExitSignal,
    *,
    clock: Clock,
    requested_mode: ExecMode = ExecMode.ALERT_ONLY,
    gates: GateReader | None = None,
    spec_hash: str | None = None,
    run_config_hash: str | None = None,
) -> TradeAlert:
    """Exits are never blocked: kill switches never stop risk reduction.

    Reviewer (4D, rule 8): an exit is never downgraded by the gates. A revoked pass
    or a changed spec/run config must not leave a PAPER_AUTO position without its
    automatic exit; the gate result is only noted. (The executor requests PAPER_AUTO
    exits only for positions it holds; revocation also has to flatten: Phase 8.)"""
    now = clock.now()
    if sig.signal_ts > now:
        raise ValueError("signal_ts is in the future: lookahead bug upstream")
    gate_mode, gate_note = resolve_exec_mode(
        sig.strategy_id, requested_mode, gates, spec_hash, run_config_hash
    )
    mode = requested_mode
    downgrade = (
        None
        if gate_mode is requested_mode or gate_note is None
        else f"exit stays {requested_mode.value} (risk reduction); gate: {gate_note}"
    )
    side = OrderSide.SELL if sig.direction is Direction.LONG else OrderSide.BUY
    fill = (
        FillStatus(state=FillState.NOT_SUBMITTED)
        if mode is ExecMode.ALERT_ONLY
        else FillStatus(state=FillState.PAPER_PENDING, side=side, signal_price=sig.signal_price)
    )
    return TradeAlert(
        alert_id=_alert_id(sig.strategy_id, sig.symbol, sig.signal_ts, AlertAction.EXIT),
        action=AlertAction.EXIT,
        symbol=sig.symbol,
        strategy_id=sig.strategy_id,
        exec_mode=mode,
        ts=now,
        exit=ExitInfo(
            direction=sig.direction,
            shares=sig.shares,
            reason=sig.reason,
            signal_price=sig.signal_price,
            entry_fill_price=sig.entry_fill_price,
        ),
        regime=sig.regime,
        fill=fill,
        notes=(downgrade,) if downgrade else (),
    )


def _follow_up(alert: TradeAlert, fill: FillStatus, suffix: str, clock: Clock) -> TradeAlert:
    data = alert.model_dump()
    data["fill"] = fill
    data["ts"] = clock.now()
    data["alert_id"] = f"{alert.alert_id}:{suffix}"  # validated <= 128; never truncated
    return TradeAlert.model_validate(data)


def with_submitted(alert: TradeAlert, *, clock: Clock) -> TradeAlert:
    """Follow-up once the executor acknowledges the paper order (Phase 8 calls this)."""
    if alert.fill.state is not FillState.PAPER_PENDING:
        raise ValueError("only a PAPER_PENDING alert can become PAPER_SUBMITTED")
    fill = alert.fill.model_copy(update={"state": FillState.PAPER_SUBMITTED})
    return _follow_up(alert, fill, "submitted", clock)


def with_fill(alert: TradeAlert, fill_price: Decimal, *, clock: Clock) -> TradeAlert:
    """Follow-up once a PAPER_SUBMITTED order fills (executor reports, Phase 8)."""
    if alert.fill.state is not FillState.PAPER_SUBMITTED:
        raise ValueError("only a PAPER_SUBMITTED alert can become PAPER_FILLED")
    fill = FillStatus(
        state=FillState.PAPER_FILLED,
        side=alert.fill.side,
        signal_price=alert.fill.signal_price,
        fill_price=require_decimal("fill_price", fill_price),
    )
    return _follow_up(alert, fill, "filled", clock)
