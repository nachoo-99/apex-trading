"""DryRunConnector — credential-free boot, simulated fills, idempotency."""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

from config import get_settings
from connectors import build_connector
from connectors.dry_run import DryRunConnector
from models import Order, OrderStatus, OrderType, Side


def _market_order(symbol: str = "AAPL", side: Side = Side.BUY, qty: str = "10") -> Order:
    return Order(
        symbol=symbol,
        side=side,
        order_type=OrderType.MARKET,
        quantity=Decimal(qty),
    )


# ---------------------------------------------------------------------------
# Connect / factory
# ---------------------------------------------------------------------------


async def test_connect_requires_no_credentials() -> None:
    conn = DryRunConnector(starting_cash=Decimal("50000"))
    await conn.connect()  # must not raise — no API keys anywhere
    assert conn._connected is True
    await conn.disconnect()
    assert conn._connected is False


def test_build_connector_selects_dry_run_by_mode() -> None:
    conn = build_connector(get_settings(), mode="dry-run")
    assert isinstance(conn, DryRunConnector)
    assert conn.name == "dry_run"


# ---------------------------------------------------------------------------
# Simulated fills
# ---------------------------------------------------------------------------


async def test_place_order_simulates_fill_at_reference_price() -> None:
    conn = DryRunConnector(starting_cash=Decimal("100000"))
    conn.set_reference_price("AAPL", Decimal("150"))
    order = _market_order(qty="10")

    filled = await conn.place_order(order)

    assert filled.status == OrderStatus.FILLED
    assert filled.filled_quantity == Decimal("10")
    assert filled.average_fill_price == Decimal("150")
    assert filled.broker_order_id is not None
    assert filled.filled_at is not None


async def test_fill_price_falls_back_to_default_when_unknown() -> None:
    conn = DryRunConnector(starting_cash=Decimal("100000"), default_price=Decimal("100"))
    filled = await conn.place_order(_market_order(symbol="ZZZZ", qty="1"))
    assert filled.average_fill_price == Decimal("100")


async def test_limit_price_takes_priority_over_reference() -> None:
    conn = DryRunConnector()
    conn.set_reference_price("AAPL", Decimal("150"))
    order = Order(
        symbol="AAPL",
        side=Side.BUY,
        order_type=OrderType.LIMIT,
        quantity=Decimal("5"),
        limit_price=Decimal("140"),
    )
    filled = await conn.place_order(order)
    assert filled.average_fill_price == Decimal("140")


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


async def test_resubmit_same_client_order_id_does_not_double_fill() -> None:
    conn = DryRunConnector(starting_cash=Decimal("100000"))
    conn.set_reference_price("AAPL", Decimal("100"))
    order = _market_order(qty="10")

    first = await conn.place_order(order)
    cash_after_first = conn._cash
    second = await conn.place_order(order)  # same client_order_id

    assert second.client_order_id == first.client_order_id
    assert second.broker_order_id == first.broker_order_id
    # Cash and position must only move once.
    assert conn._cash == cash_after_first
    positions = await conn.get_positions()
    assert len(positions) == 1
    assert positions[0].quantity == Decimal("10")


async def test_get_order_by_client_id_roundtrip() -> None:
    conn = DryRunConnector()
    conn.set_reference_price("AAPL", Decimal("100"))
    order = _market_order(qty="3")
    filled = await conn.place_order(order)

    found = await conn.get_order_by_client_id(order.client_order_id)
    assert found is not None
    assert found.broker_order_id == filled.broker_order_id

    assert await conn.get_order_by_client_id(uuid4()) is None


# ---------------------------------------------------------------------------
# Book-keeping: positions + cash + equity
# ---------------------------------------------------------------------------


async def test_buy_updates_position_and_cash() -> None:
    conn = DryRunConnector(starting_cash=Decimal("100000"))
    conn.set_reference_price("AAPL", Decimal("200"))

    await conn.place_order(_market_order(qty="10"))  # buy 10 @ 200 = 2000

    assert conn._cash == Decimal("98000")
    positions = await conn.get_positions()
    assert len(positions) == 1
    pos = positions[0]
    assert pos.symbol == "AAPL"
    assert pos.quantity == Decimal("10")
    assert pos.average_entry_price == Decimal("200")


async def test_equity_conserved_at_fill_moment() -> None:
    conn = DryRunConnector(starting_cash=Decimal("100000"))
    conn.set_reference_price("AAPL", Decimal("200"))
    await conn.place_order(_market_order(qty="10"))
    # cash 98000 + market value 10*200 = 100000 → equity unchanged at fill.
    snap = await conn.get_equity()
    assert snap.equity == Decimal("100000")
    assert snap.cash == Decimal("98000")


async def test_sell_all_closes_position_and_returns_cash() -> None:
    conn = DryRunConnector(starting_cash=Decimal("100000"))
    conn.set_reference_price("AAPL", Decimal("100"))
    await conn.place_order(_market_order(qty="10"))  # buy 10 @ 100

    conn.set_reference_price("AAPL", Decimal("120"))
    await conn.place_order(_market_order(side=Side.SELL, qty="10"))  # sell 10 @ 120

    positions = await conn.get_positions()
    assert positions == []  # flat → dropped
    # Cash math: started 100000, spent 1000 on the buy, received 1200 on the sell.
    assert conn._cash == Decimal("100200")
    snap = await conn.get_equity()
    assert snap.equity == Decimal("100200")


async def test_weighted_average_entry_on_add() -> None:
    conn = DryRunConnector(starting_cash=Decimal("100000"))
    conn.set_reference_price("AAPL", Decimal("100"))
    await conn.place_order(_market_order(qty="10"))  # 10 @ 100
    conn.set_reference_price("AAPL", Decimal("200"))
    await conn.place_order(_market_order(qty="10"))  # +10 @ 200

    positions = await conn.get_positions()
    assert positions[0].quantity == Decimal("20")
    assert positions[0].average_entry_price == Decimal("150")  # (1000+2000)/20


# ---------------------------------------------------------------------------
# Market data stream
# ---------------------------------------------------------------------------


async def test_stream_prices_yields_quotes_and_records_last_price() -> None:
    conn = DryRunConnector(tick_interval_seconds=0.0)
    stream = conn.stream_prices(["AAPL", "MSFT"])
    q1 = await stream.__anext__()
    q2 = await stream.__anext__()
    assert q1.bid > 0 and q1.ask >= q1.bid
    assert {q1.symbol, q2.symbol} <= {"AAPL", "MSFT"}
    # The stream feeds the fill-price book.
    assert conn._last_prices.get(q1.symbol) is not None


async def test_get_equity_stays_positive_with_no_activity() -> None:
    conn = DryRunConnector(starting_cash=Decimal("100000"))
    snap = await conn.get_equity()
    assert snap.equity == Decimal("100000")
    assert snap.high_water_mark >= snap.equity
    assert snap.buying_power == Decimal("100000")
