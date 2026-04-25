"""Six-rule risk engine coverage.

One test per rule plus state-feedback cases (``record_trade_result``). The
engine is deterministic and synchronous — no asyncio here.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

from config.settings import (
    RiskCircuitBreakerConfig,
    RiskConfig,
    RiskRules,
    VarConfig,
)
from models import (
    AccountSnapshot,
    Position,
    Side,
    Signal,
    SignalAction,
    Trade,
)
from risk.circuit_breaker import RiskCircuitBreaker, RiskTripReason
from risk.engine import RiskEngine


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _rules(**overrides) -> RiskRules:  # type: ignore[no-untyped-def]
    kwargs = dict(
        max_position_size_pct=Decimal("0.05"),
        max_total_exposure_pct=Decimal("0.70"),
        max_drawdown_pct=Decimal("0.20"),
        max_open_positions=3,
        max_consecutive_losses=4,
        cooldown_after_loss_minutes=15,
    )
    kwargs.update(overrides)
    return RiskRules(**kwargs)


def _engine(rules: RiskRules | None = None) -> RiskEngine:
    cfg = RiskConfig(
        rules=rules or _rules(),
        circuit_breaker=RiskCircuitBreakerConfig(),
        var=VarConfig(),
    )
    return RiskEngine(cfg, breaker=RiskCircuitBreaker())


def _account(
    *,
    equity: str = "100000",
    hwm: str = "100000",
) -> AccountSnapshot:
    return AccountSnapshot(
        equity=Decimal(equity),
        cash=Decimal(equity),
        buying_power=Decimal(equity),
        portfolio_value=Decimal(equity),
        high_water_mark=Decimal(hwm),
    )


def _position(symbol: str, qty: str, price: str = "100") -> Position:
    return Position(
        symbol=symbol,
        quantity=Decimal(qty),
        average_entry_price=Decimal("100"),
        current_price=Decimal(price),
        unrealized_pnl=Decimal("0"),
        opened_at=datetime.now(tz=timezone.utc),
    )


def _signal(
    *,
    symbol: str = "AAPL",
    action: SignalAction = SignalAction.ENTER_LONG,
    qty_hint: str | None = None,
) -> Signal:
    return Signal(
        strategy_id="s1",
        symbol=symbol,
        action=action,
        confidence=0.8,
        quantity_hint=Decimal(qty_hint) if qty_hint else None,
    )


def _closed_trade(*, symbol: str, pnl: str) -> Trade:
    entry_order = uuid4()
    exit_order = uuid4()
    now = datetime.now(tz=timezone.utc)
    return Trade(
        strategy_id="s1",
        symbol=symbol,
        side=Side.BUY,
        entry_price=Decimal("100"),
        entry_quantity=Decimal("1"),
        entry_order_id=entry_order,
        entry_time=now - timedelta(minutes=1),
        exit_price=Decimal("101"),
        exit_order_id=exit_order,
        exit_time=now,
        realized_pnl=Decimal(pnl),
        status="closed",  # type: ignore[arg-type]
    )


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_approves_clean_signal() -> None:
    eng = _engine()
    decision = eng.check(
        _signal(),
        account=_account(),
        positions=[],
        reference_price=Decimal("100"),
    )
    assert decision.approved
    # 5% of 100k at $100 = 50 shares.
    assert decision.sized_quantity == Decimal("50.0000")


# ---------------------------------------------------------------------------
# Rule 1 — max_position_size_pct
# ---------------------------------------------------------------------------


def test_size_capped_by_rule_one() -> None:
    eng = _engine()
    # Hint of 10,000 shares at $100 = $1M, cap is 5% of $100k = $5k = 50 shares.
    decision = eng.check(
        _signal(qty_hint="10000"),
        account=_account(),
        positions=[],
        reference_price=Decimal("100"),
    )
    assert decision.approved
    assert decision.sized_quantity == Decimal("50.0000")


# ---------------------------------------------------------------------------
# Rule 2 — max_total_exposure_pct
# ---------------------------------------------------------------------------


def test_rejects_when_total_exposure_would_exceed_cap() -> None:
    eng = _engine(_rules(max_total_exposure_pct=Decimal("0.10")))
    # 9% of equity already deployed, cap is 10% — new 5% trade overflows.
    existing = _position("MSFT", qty="90", price="100")  # $9000 notional
    decision = eng.check(
        _signal(),  # candidate up to 5% = $5000
        account=_account(),
        positions=[existing],
        reference_price=Decimal("100"),
    )
    assert not decision.approved
    rules = {r.rule for r in decision.rejections}
    assert "max_total_exposure_pct" in rules


# ---------------------------------------------------------------------------
# Rule 3 — max_drawdown_pct
# ---------------------------------------------------------------------------


def test_drawdown_exceeded_trips_breaker() -> None:
    eng = _engine()
    decision = eng.check(
        _signal(),
        # 25% drawdown from HWM
        account=_account(equity="75000", hwm="100000"),
        positions=[],
        reference_price=Decimal("100"),
    )
    assert not decision.approved
    assert decision.tripped_breaker
    assert eng.circuit_breaker.is_tripped
    assert eng.circuit_breaker.last_event.reason == RiskTripReason.MAX_DRAWDOWN


# ---------------------------------------------------------------------------
# Rule 4 — max_open_positions
# ---------------------------------------------------------------------------


def test_rejects_when_cap_on_positions_reached() -> None:
    eng = _engine()
    positions = [
        _position("AAPL", qty="1"),
        _position("MSFT", qty="1"),
        _position("GOOG", qty="1"),
    ]
    decision = eng.check(
        _signal(symbol="NVDA"),
        account=_account(),
        positions=positions,
        reference_price=Decimal("100"),
    )
    assert not decision.approved
    assert any(r.rule == "max_open_positions" for r in decision.rejections)


def test_existing_symbol_may_re_enter_at_cap() -> None:
    eng = _engine()
    positions = [
        _position("AAPL", qty="1"),
        _position("MSFT", qty="1"),
        _position("GOOG", qty="1"),
    ]
    decision = eng.check(
        _signal(symbol="AAPL"),
        account=_account(),
        positions=positions,
        reference_price=Decimal("100"),
    )
    # already holding AAPL — cap doesn't fire
    assert decision.approved


# ---------------------------------------------------------------------------
# Rule 5 — max_consecutive_losses
# ---------------------------------------------------------------------------


def test_consecutive_losses_trips_breaker() -> None:
    eng = _engine(_rules(max_consecutive_losses=3))
    for i in range(3):
        eng.record_trade_result(_closed_trade(symbol=f"SYM{i}", pnl="-10"))
    assert eng.circuit_breaker.is_tripped
    assert eng.circuit_breaker.last_event.reason == RiskTripReason.CONSECUTIVE_LOSSES


def test_win_resets_streak() -> None:
    eng = _engine(_rules(max_consecutive_losses=3))
    eng.record_trade_result(_closed_trade(symbol="A", pnl="-10"))
    eng.record_trade_result(_closed_trade(symbol="A", pnl="-10"))
    eng.record_trade_result(_closed_trade(symbol="A", pnl="5"))  # win
    assert eng.consecutive_losses == 0
    assert eng.circuit_breaker.is_armed


# ---------------------------------------------------------------------------
# Rule 6 — cooldown_after_loss_minutes
# ---------------------------------------------------------------------------


def test_cooldown_blocks_re_entry_after_loss() -> None:
    eng = _engine(_rules(cooldown_after_loss_minutes=30))
    eng.record_trade_result(_closed_trade(symbol="AAPL", pnl="-50"))
    decision = eng.check(
        _signal(symbol="AAPL"),
        account=_account(),
        positions=[],
        reference_price=Decimal("100"),
    )
    assert not decision.approved
    assert any(r.rule == "cooldown_after_loss_minutes" for r in decision.rejections)


def test_cooldown_does_not_apply_to_other_symbols() -> None:
    eng = _engine()
    eng.record_trade_result(_closed_trade(symbol="AAPL", pnl="-50"))
    decision = eng.check(
        _signal(symbol="MSFT"),
        account=_account(),
        positions=[],
        reference_price=Decimal("100"),
    )
    assert decision.approved


def test_cooldown_cleared_on_win() -> None:
    eng = _engine()
    eng.record_trade_result(_closed_trade(symbol="AAPL", pnl="-50"))
    eng.record_trade_result(_closed_trade(symbol="AAPL", pnl="50"))
    decision = eng.check(
        _signal(symbol="AAPL"),
        account=_account(),
        positions=[],
        reference_price=Decimal("100"),
    )
    assert decision.approved


# ---------------------------------------------------------------------------
# Breaker-tripped short-circuit
# ---------------------------------------------------------------------------


def test_tripped_breaker_rejects_everything() -> None:
    eng = _engine()
    eng.circuit_breaker.trip_nowait(RiskTripReason.PANIC, "manual")
    decision = eng.check(
        _signal(),
        account=_account(),
        positions=[],
        reference_price=Decimal("100"),
    )
    assert not decision.approved
    assert decision.rejections[0].rule == "circuit_breaker"


# ---------------------------------------------------------------------------
# Exits bypass entry-only caps
# ---------------------------------------------------------------------------


def test_exit_signal_permitted_at_position_cap() -> None:
    eng = _engine()
    positions = [
        _position("AAPL", qty="10"),
        _position("MSFT", qty="1"),
        _position("GOOG", qty="1"),
    ]
    decision = eng.check(
        _signal(symbol="AAPL", action=SignalAction.EXIT_LONG),
        account=_account(),
        positions=positions,
        reference_price=Decimal("100"),
    )
    assert decision.approved
    assert decision.sized_quantity == Decimal("10")


# ---------------------------------------------------------------------------
# Reset hook
# ---------------------------------------------------------------------------


def test_manual_reset_clears_state() -> None:
    eng = _engine()
    eng.record_trade_result(_closed_trade(symbol="AAPL", pnl="-5"))
    assert eng.consecutive_losses == 1
    eng.reset_loss_streak()
    assert eng.consecutive_losses == 0
