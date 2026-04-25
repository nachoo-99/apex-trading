"""Domain-model invariants.

Hand-written over property-based testing here to keep the test code scan-
able — every assertion maps 1:1 to a validator in ``models.py``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest
from pydantic import ValidationError

from models import (
    AccountSnapshot,
    Fill,
    Order,
    OrderStatus,
    OrderType,
    Position,
    Quote,
    Side,
    Signal,
    SignalAction,
    TimeInForce,
    Trade,
    TradeStatus,
)


# ---------------------------------------------------------------------------
# Signal
# ---------------------------------------------------------------------------


def test_signal_uppercases_symbol() -> None:
    sig = Signal(
        strategy_id="s1",
        symbol="aapl",
        action=SignalAction.ENTER_LONG,
        confidence=0.7,
    )
    assert sig.symbol == "AAPL"


def test_signal_confidence_bounds() -> None:
    with pytest.raises(ValidationError):
        Signal(
            strategy_id="s1",
            symbol="AAPL",
            action=SignalAction.ENTER_LONG,
            confidence=1.1,
        )


# ---------------------------------------------------------------------------
# Order
# ---------------------------------------------------------------------------


def _base_order(**overrides) -> Order:  # type: ignore[no-untyped-def]
    kwargs = dict(
        symbol="AAPL",
        side=Side.BUY,
        order_type=OrderType.MARKET,
        quantity=Decimal("10"),
    )
    kwargs.update(overrides)
    return Order(**kwargs)


def test_order_client_order_id_is_unique_per_instance() -> None:
    a = _base_order()
    b = _base_order()
    assert a.client_order_id != b.client_order_id


def test_limit_order_requires_limit_price() -> None:
    with pytest.raises(ValidationError, match="LIMIT order requires limit_price"):
        _base_order(order_type=OrderType.LIMIT)


def test_stop_order_requires_stop_price() -> None:
    with pytest.raises(ValidationError, match="STOP order requires stop_price"):
        _base_order(order_type=OrderType.STOP)


def test_stop_limit_requires_both_prices() -> None:
    with pytest.raises(ValidationError, match="STOP_LIMIT"):
        _base_order(order_type=OrderType.STOP_LIMIT)
    with pytest.raises(ValidationError, match="STOP_LIMIT"):
        _base_order(order_type=OrderType.STOP_LIMIT, limit_price=Decimal("10"))


def test_filled_quantity_cannot_exceed_quantity() -> None:
    with pytest.raises(ValidationError, match="cannot exceed"):
        _base_order(quantity=Decimal("5"), filled_quantity=Decimal("6"))


def test_remaining_quantity() -> None:
    order = _base_order(quantity=Decimal("10"), filled_quantity=Decimal("3"))
    assert order.remaining_quantity() == Decimal("7")


@pytest.mark.parametrize(
    "status,expected",
    [
        (OrderStatus.PENDING, False),
        (OrderStatus.SUBMITTED, False),
        (OrderStatus.PARTIALLY_FILLED, False),
        (OrderStatus.FILLED, True),
        (OrderStatus.CANCELLED, True),
        (OrderStatus.REJECTED, True),
        (OrderStatus.EXPIRED, True),
    ],
)
def test_order_is_terminal(status: OrderStatus, expected: bool) -> None:
    assert _base_order(status=status).is_terminal() is expected


def test_order_frozen() -> None:
    order = _base_order()
    with pytest.raises(ValidationError):
        order.symbol = "MSFT"  # type: ignore[misc]


# ---------------------------------------------------------------------------
# Fill
# ---------------------------------------------------------------------------


def test_fill_notional() -> None:
    fill = Fill(
        order_id=uuid4(),
        client_order_id=uuid4(),
        broker_fill_id="f-1",
        symbol="AAPL",
        side=Side.BUY,
        quantity=Decimal("4"),
        price=Decimal("100"),
    )
    assert fill.notional == Decimal("400")


# ---------------------------------------------------------------------------
# Position
# ---------------------------------------------------------------------------


def _position(qty: Decimal, price: Decimal = Decimal("100")) -> Position:
    return Position(
        symbol="AAPL",
        quantity=qty,
        average_entry_price=Decimal("100"),
        current_price=price,
        unrealized_pnl=Decimal("0"),
        opened_at=datetime.now(tz=timezone.utc),
    )


def test_position_side_flags() -> None:
    assert _position(Decimal("10")).is_long
    assert _position(Decimal("-5")).is_short
    assert _position(Decimal("0")).is_flat


def test_position_market_value_signed() -> None:
    assert _position(Decimal("10"), Decimal("150")).market_value == Decimal("1500")
    assert _position(Decimal("-2"), Decimal("150")).market_value == Decimal("-300")


# ---------------------------------------------------------------------------
# Trade
# ---------------------------------------------------------------------------


def _open_trade(side: Side = Side.BUY) -> Trade:
    return Trade(
        strategy_id="s1",
        symbol="AAPL",
        side=side,
        entry_price=Decimal("100"),
        entry_quantity=Decimal("10"),
        entry_order_id=uuid4(),
        entry_time=datetime.now(tz=timezone.utc),
    )


def test_trade_close_long_profit() -> None:
    t = _open_trade(Side.BUY)
    closed = t.close(
        exit_price=Decimal("110"),
        exit_order_id=uuid4(),
        exit_time=datetime.now(tz=timezone.utc),
    )
    assert closed.status == TradeStatus.CLOSED
    assert closed.realized_pnl == Decimal("100")  # (110-100)*10
    assert closed.is_win is True


def test_trade_close_short_profit() -> None:
    t = _open_trade(Side.SELL)
    closed = t.close(
        exit_price=Decimal("90"),
        exit_order_id=uuid4(),
        exit_time=datetime.now(tz=timezone.utc),
    )
    assert closed.realized_pnl == Decimal("100")  # (90-100)*10*-1
    assert closed.is_win is True


def test_trade_commission_subtracted() -> None:
    t = _open_trade(Side.BUY)
    closed = t.close(
        exit_price=Decimal("110"),
        exit_order_id=uuid4(),
        exit_time=datetime.now(tz=timezone.utc),
        commission=Decimal("5"),
    )
    assert closed.realized_pnl == Decimal("95")
    assert closed.commission == Decimal("5")


def test_closed_trade_cannot_miss_fields() -> None:
    with pytest.raises(ValidationError, match="closed trade missing"):
        Trade(
            strategy_id="s1",
            symbol="AAPL",
            side=Side.BUY,
            entry_price=Decimal("100"),
            entry_quantity=Decimal("10"),
            entry_order_id=uuid4(),
            entry_time=datetime.now(tz=timezone.utc),
            status=TradeStatus.CLOSED,
        )


# ---------------------------------------------------------------------------
# AccountSnapshot
# ---------------------------------------------------------------------------


def test_drawdown_zero_when_at_hwm() -> None:
    s = AccountSnapshot(
        equity=Decimal("100000"),
        cash=Decimal("50000"),
        buying_power=Decimal("50000"),
        portfolio_value=Decimal("100000"),
        high_water_mark=Decimal("100000"),
    )
    assert s.drawdown_pct == Decimal("0")


def test_drawdown_fraction() -> None:
    s = AccountSnapshot(
        equity=Decimal("80000"),
        cash=Decimal("10000"),
        buying_power=Decimal("20000"),
        portfolio_value=Decimal("70000"),
        high_water_mark=Decimal("100000"),
    )
    assert s.drawdown_pct == Decimal("0.2")


# ---------------------------------------------------------------------------
# Quote
# ---------------------------------------------------------------------------


def test_quote_mid_and_spread() -> None:
    q = Quote(symbol="AAPL", bid=Decimal("99"), ask=Decimal("101"))
    assert q.mid == Decimal("100")
    # (101-99)/100 * 10000 = 200 bps
    assert q.spread_bps == Decimal("200")


# Reference used across Phase 2 tests — import keeps linters quiet.
_ = (TimeInForce, timedelta)
