"""Schema validation, slippage math, ET/DST formatting, n/a rendering, text escaping."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError
from tests.alerts.helpers import T_OPEN, exit_signal

from kestrel_alerts.builder import build_exit_alert
from kestrel_alerts.formatting import clean, et, render_text, slack_payload
from kestrel_alerts.schema import (
    AlertAction,
    BlockedRule,
    CatalystFlags,
    CatalystStatus,
    ExecMode,
    FillState,
    FillStatus,
    OrderSide,
    TradeAlert,
    TradePlan,
    slippage_bps,
)
from kestrel_core.clock import FakeClock
from kestrel_core.domain_types import Direction


def _plan(**over: object) -> TradePlan:
    data: dict[str, object] = {
        "direction": Direction.LONG,
        "entry_trigger": "x",
        "entry_price": Decimal(100),
        "stop_price": Decimal(99),
        "exit_rule": "y",
    }
    data.update(over)
    return TradePlan.model_validate(data)


def test_slippage_sign_is_adverse_positive() -> None:
    assert slippage_bps(OrderSide.BUY, Decimal(100), Decimal("100.10")) == Decimal("10.00")
    assert slippage_bps(OrderSide.BUY, Decimal(100), Decimal("99.90")) == Decimal("-10.00")
    assert slippage_bps(OrderSide.SELL, Decimal(100), Decimal("99.90")) == Decimal("10.00")


@pytest.mark.parametrize(
    "over",
    [
        {"stop_price": Decimal(101)},  # long stop above entry
        {"direction": Direction.SHORT},  # short stop below entry
        {"target_price": Decimal(99)},  # long target below entry
        {"entry_price": Decimal(0)},
        {"entry_trigger": ""},
        {"entry_trigger": "z" * 281},
    ],
)
def test_plan_rejects_bad_input(over: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _plan(**over)


def test_reward_risk_na_without_target() -> None:
    assert _plan().reward_risk is None
    assert _plan(target_price=Decimal(103)).reward_risk == Decimal("3.00")


def test_fill_status_consistency() -> None:
    with pytest.raises(ValidationError):
        FillStatus(state=FillState.PAPER_FILLED, side=OrderSide.BUY)
    with pytest.raises(ValidationError):
        FillStatus(state=FillState.BLOCKED)
    with pytest.raises(ValidationError):
        FillStatus(state=FillState.NOT_SUBMITTED, blocked_rule=BlockedRule.KILL_SWITCH)
    with pytest.raises(ValidationError):
        FillStatus(state=FillState.NOT_SUBMITTED, fill_price=Decimal(1))


def _alert(**over: object) -> TradeAlert:
    data: dict[str, object] = {
        "alert_id": "fixture-orb:qqq:x:buy",
        "action": AlertAction.BLOCKED,
        "symbol": "QQQ",
        "strategy_id": "fixture-orb",
        "exec_mode": ExecMode.ALERT_ONLY,
        "ts": T_OPEN,
        "plan": _plan(),
        "fill": FillStatus(
            state=FillState.BLOCKED, blocked_rule=BlockedRule.KILL_SWITCH, blocked_detail="d"
        ),
    }
    data.update(over)
    return TradeAlert.model_validate(data)


def test_alert_shape_rules() -> None:
    _alert()
    with pytest.raises(ValidationError):  # BUY without sizing
        _alert(action=AlertAction.BUY, fill=FillStatus(state=FillState.NOT_SUBMITTED))
    with pytest.raises(ValidationError):  # EXIT with a plan
        _alert(action=AlertAction.EXIT)
    with pytest.raises(ValidationError):  # BLOCKED action without BLOCKED fill
        _alert(fill=FillStatus(state=FillState.NOT_SUBMITTED))
    with pytest.raises(ValidationError):  # naive timestamp
        _alert(ts=datetime(2026, 12, 21, 10, 31))  # noqa: DTZ001
    with pytest.raises(ValidationError):  # extra field
        _alert(confidence=0.9)


def test_alert_only_cannot_claim_paper_fill() -> None:
    clock = FakeClock(T_OPEN)
    a = build_exit_alert(exit_signal(), clock=clock)
    data = a.model_dump()
    data["fill"] = FillStatus(state=FillState.PAPER_SUBMITTED)
    with pytest.raises(ValidationError):
        TradeAlert.model_validate(data)


def test_et_rendering_handles_dst() -> None:
    assert et(datetime(2026, 12, 21, 15, 31, tzinfo=UTC)) == "2026-12-21 10:31:00 EST"
    assert et(datetime(2026, 7, 1, 14, 0, tzinfo=UTC)) == "2026-07-01 10:00:00 EDT"


def test_clean_blocks_mentions_links_and_fake_lines() -> None:
    s = clean("<!channel> <https://evil.example|click> @here\nStatus: FILLED & ok\x00")
    assert "<" not in s
    assert ">" not in s
    assert "\n" not in s
    assert "@" not in s
    assert "&amp;" in s
    assert "\x00" not in s
    assert len(clean("a" * 5000)) <= 300


def test_render_blocked_shows_rule_and_na() -> None:
    lines = render_text(_alert())
    assert lines[0] == "BLOCKED QQQ | fixture-orb | ALERT_ONLY | 2026-12-21 10:31:00 EST"
    text = "\n".join(lines)
    assert "Status: BLOCKED by kill_switch: d" in text
    assert "Target: n/a | R:R n/a" in text
    assert "Size: n/a" in text
    assert "Regime: n/a | Catalyst: n/a" in text


def test_render_exit() -> None:
    a = build_exit_alert(exit_signal(), clock=FakeClock(T_OPEN))
    text = "\n".join(render_text(a))
    assert text.startswith("EXIT QQQ")
    assert "Exit: 50 sh long @ $525.00 | entry fill $520.05" in text
    assert "Reason: target hit" in text
    assert "Invalidation" not in text


def test_render_catalyst_unavailable_and_flag() -> None:
    na = CatalystFlags(status=CatalystStatus.UNAVAILABLE, reason="timeout")
    assert "Catalyst: n/a (timeout)" in "\n".join(render_text(_alert(catalyst=na)))
    hit = CatalystFlags(
        status=CatalystStatus.OK,
        earnings_within_48h=True,
        earnings_at=datetime(2026, 12, 22, 21, 5, tzinfo=UTC),
    )
    assert "EARNINGS within 48h (2026-12-22 16:05:00 EST)" in "\n".join(
        render_text(_alert(catalyst=hit))
    )


def test_untrusted_text_in_fields_is_escaped_in_payload() -> None:
    a = _alert(plan=_plan(entry_trigger="<!here> buy now"))
    text = slack_payload(a)["text"]
    assert "<!here>" not in text
    assert "&lt;!here&gt;" in text
