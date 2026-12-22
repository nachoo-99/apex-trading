"""In-memory dry-run connector — no broker, no credentials, no network.

This connector satisfies the full :class:`BrokerConnector` contract using a
purely in-memory simulation so the whole system can boot, generate signals
and "fill" orders WITHOUT any Alpaca/Binance/IOL credentials. It is selected
by :func:`connectors.build_connector` when ``settings.dry_run`` is set
(env ``DRY_RUN=1``) or the runtime mode is ``dry-run``.

Simulation rules
----------------
* **No auth** — :meth:`connect` just flips the connected flag.
* **Simulated fills** — :meth:`place_order` immediately marks the order
  ``FILLED`` at the best price we know: the order's ``limit_price`` if set,
  else the last streamed market price for the symbol, else a configurable
  default (``DRY_RUN_DEFAULT_PRICE``, 100). Commission is zero.
* **Idempotency** — every order is stored by ``client_order_id``. Re-submitting
  the same id returns the stored order and does NOT double-fill, mirroring the
  real connectors' ``get_order_by_client_id`` guard (fault-tolerance rule 3).
* **In-memory book** — positions and cash are tracked locally and updated by
  each fill. Starting cash is configurable (``DRY_RUN_CASH``, 100000). On boot
  :meth:`restore` rebuilds the book from the fills stored in Postgres.
* **Synthetic quotes** — :meth:`stream_prices` emits a gentle random walk per
  symbol so the feed → aggregator → strategy → execution pipeline produces
  real bars and signals during a demo.
* **Real market data (optional)** — pass ``data_connector=`` (or set env
  ``DRY_RUN_DATA_SOURCE=alpaca`` for :func:`connectors.build_connector`) to
  source quotes and historical bars from a real market-data feed while order
  execution stays 100% in-memory. Every streamed quote also updates the
  reference price book, so simulated fills happen at real market prices.
  Orders NEVER reach the data connector.
"""

from __future__ import annotations

import asyncio
import os
import random
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import structlog

from connectors.base import BrokerConnector
from models import (
    AccountSnapshot,
    Order,
    OrderStatus,
    Position,
    Quote,
    Side,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

logger = structlog.get_logger(__name__)

_DEFAULT_CASH = Decimal("100000")
_DEFAULT_PRICE = Decimal("100")
_MIN_POSITIVE = Decimal("0.01")  # AccountSnapshot requires equity/hwm > 0


def _env_decimal(name: str, default: Decimal) -> Decimal:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = Decimal(raw)
    except (ArithmeticError, ValueError):
        logger.warning("dry_run.bad_env_decimal", var=name, value=raw)
        return default
    return value if value > 0 else default


class _SimPosition:
    """Mutable per-symbol book entry. Converted to :class:`Position` on read."""

    __slots__ = ("avg_entry", "opened_at", "quantity", "realized_pnl", "symbol")

    def __init__(self, symbol: str) -> None:
        self.symbol = symbol
        self.quantity = Decimal("0")
        self.avg_entry = Decimal("0")
        self.realized_pnl = Decimal("0")
        self.opened_at = datetime.now(tz=UTC)


class DryRunConnector(BrokerConnector):
    """Credential-free, network-free broker simulation."""

    name = "dry_run"
    simulated = True

    def __init__(
        self,
        *,
        starting_cash: Decimal | None = None,
        default_price: Decimal | None = None,
        tick_interval_seconds: float = 0.05,
        data_connector: BrokerConnector | None = None,
    ) -> None:
        super().__init__()
        self._data_connector = data_connector
        self._cash = starting_cash if starting_cash is not None else _env_decimal(
            "DRY_RUN_CASH", _DEFAULT_CASH
        )
        self._default_price = default_price if default_price is not None else _env_decimal(
            "DRY_RUN_DEFAULT_PRICE", _DEFAULT_PRICE
        )
        self._high_water_mark = self._cash
        self._positions: dict[str, _SimPosition] = {}
        self._orders: dict[UUID, Order] = {}
        self._last_prices: dict[str, Decimal] = {}
        self._tick_interval = max(0.0, float(tick_interval_seconds))

    # ---- lifecycle ------------------------------------------------------

    async def connect(self) -> None:
        self._connected = True
        self._log.info(
            "dry_run.connected",
            starting_cash=str(self._cash),
            default_price=str(self._default_price),
            data_source=self._data_connector.name if self._data_connector else "synthetic",
        )

    async def disconnect(self) -> None:
        if self._data_connector is not None:
            try:
                await self._data_connector.disconnect()
            except Exception as exc:
                self._log.warning("dry_run.data_disconnect_failed", error=str(exc))
        self._connected = False
        self._log.info("dry_run.disconnected")

    async def restore(self, orders: Sequence[Order]) -> int:
        """Rebuild positions, cash and high-water mark after a restart.

        ``orders`` are the simulated fills from the ledger, oldest first.
        Orders already in the book are skipped.
        """
        restored = 0
        for order in orders:
            price = order.average_fill_price
            if (
                order.client_order_id in self._orders
                or price is None
                or order.filled_quantity <= 0
            ):
                continue
            self._apply_fill(
                order.symbol,
                order.side,
                order.filled_quantity,
                price,
                filled_at=order.filled_at,
            )
            self._orders[order.client_order_id] = order
            await self.get_equity()  # moves the high-water mark
            restored += 1
        if restored:
            self._log.info(
                "dry_run.restored",
                orders=restored,
                cash=str(self._cash),
                open_positions=len(self._positions),
            )
        return restored

    # ---- price helpers --------------------------------------------------

    def set_reference_price(self, symbol: str, price: Decimal) -> None:
        """Record the latest known market price for fill simulation."""
        if price > 0:
            self._last_prices[symbol.upper()] = price

    def _fill_price(self, order: Order) -> Decimal:
        if order.limit_price is not None:
            return order.limit_price
        last = self._last_prices.get(order.symbol.upper())
        if last is not None and last > 0:
            return last
        return self._default_price

    # ---- orders ---------------------------------------------------------

    async def place_order(self, order: Order) -> Order:
        # Idempotency: a re-submitted client_order_id must NOT double-fill.
        existing = self._orders.get(order.client_order_id)
        if existing is not None:
            self._log.warning(
                "dry_run.duplicate_client_order_id",
                client_order_id=str(order.client_order_id),
            )
            return existing

        price = self._fill_price(order)
        now = datetime.now(tz=UTC)
        filled = order.model_copy(
            update={
                "broker_order_id": f"dry-{uuid4().hex[:12]}",
                "status": OrderStatus.FILLED,
                "filled_quantity": order.quantity,
                "average_fill_price": price,
                "submitted_at": now,
                "filled_at": now,
                "updated_at": now,
            }
        )
        self._apply_fill(filled.symbol, filled.side, filled.quantity, price)
        self._orders[order.client_order_id] = filled
        self._log.info(
            "dry_run.filled",
            client_order_id=str(filled.client_order_id),
            symbol=filled.symbol,
            side=filled.side.value,
            qty=str(filled.quantity),
            price=str(price),
        )
        return filled

    async def cancel_order(self, broker_order_id: str) -> bool:
        # Fills are instantaneous in the sim, so there is nothing to cancel.
        self._log.info("dry_run.cancel_noop", broker_order_id=broker_order_id)
        return False

    async def get_order_by_client_id(self, client_order_id: UUID) -> Order | None:
        return self._orders.get(client_order_id)

    # ---- book-keeping ---------------------------------------------------

    def _apply_fill(
        self,
        symbol: str,
        side: Side,
        quantity: Decimal,
        price: Decimal,
        *,
        filled_at: datetime | None = None,
    ) -> None:
        symbol = symbol.upper()
        signed = quantity if side == Side.BUY else -quantity
        self._last_prices[symbol] = price
        pos = self._positions.get(symbol)
        if pos is None:
            pos = _SimPosition(symbol)
            if filled_at is not None:
                pos.opened_at = filled_at
            self._positions[symbol] = pos

        old_qty = pos.quantity
        new_qty = old_qty + signed
        self._cash -= signed * price  # buy spends cash, sell adds cash

        if old_qty == 0 or (old_qty > 0) == (signed > 0):
            # Opening or adding in the same direction → weighted-average entry.
            total_cost = pos.avg_entry * abs(old_qty) + price * quantity
            denom = abs(new_qty)
            pos.avg_entry = total_cost / denom if denom > 0 else price
        else:
            # Reducing / closing / flipping → realise P&L on the closed portion.
            closed = min(abs(signed), abs(old_qty))
            direction = Decimal("1") if old_qty > 0 else Decimal("-1")
            pos.realized_pnl += (price - pos.avg_entry) * closed * direction
            if abs(signed) > abs(old_qty):
                # Flipped through zero — remainder opens at the fill price.
                pos.avg_entry = price

        pos.quantity = new_qty
        if new_qty == 0:
            # Flat — drop it so we never emit a zero-qty Position.
            self._positions.pop(symbol, None)

    def _mark_price(self, symbol: str) -> Decimal:
        last = self._last_prices.get(symbol)
        pos = self._positions.get(symbol)
        if last is not None and last > 0:
            return last
        if pos is not None and pos.avg_entry > 0:
            return pos.avg_entry
        return self._default_price

    async def get_positions(self) -> list[Position]:
        out: list[Position] = []
        for symbol, pos in self._positions.items():
            if pos.quantity == 0:
                continue
            current = self._mark_price(symbol)
            unrealized = (current - pos.avg_entry) * pos.quantity
            out.append(
                Position(
                    symbol=symbol,
                    quantity=pos.quantity,
                    average_entry_price=pos.avg_entry,
                    current_price=current,
                    unrealized_pnl=unrealized,
                    realized_pnl=pos.realized_pnl,
                    opened_at=pos.opened_at,
                )
            )
        return out

    async def get_equity(self) -> AccountSnapshot:
        market_value = sum(
            (self._mark_price(s) * p.quantity for s, p in self._positions.items()),
            Decimal("0"),
        )
        equity = self._cash + market_value
        if equity <= 0:
            equity = _MIN_POSITIVE
        self._high_water_mark = max(self._high_water_mark, equity)
        buying_power = self._cash if self._cash > 0 else Decimal("0")
        return AccountSnapshot(
            equity=equity,
            cash=self._cash,
            buying_power=buying_power,
            portfolio_value=equity,
            high_water_mark=max(self._high_water_mark, _MIN_POSITIVE),
            as_of=datetime.now(tz=UTC),
        )

    # ---- market data ----------------------------------------------------

    def stream_prices(self, symbols: Sequence[str]) -> AsyncIterator[Quote]:
        if self._data_connector is not None:
            return _TappedQuoteStream(self, self._data_connector.stream_prices(symbols))
        return _SimQuoteStream(self, list(symbols), self._tick_interval)

    async def get_historical_bars(self, symbol: str, limit: int = 60) -> list[Any]:
        if self._data_connector is not None:
            return await self._data_connector.get_historical_bars(symbol, limit=limit)
        return []


class _TappedQuoteStream:
    """Pass-through over a real market-data stream that records last prices.

    Each quote updates the dry-run reference-price book before being yielded,
    so simulated fills execute at real market prices instead of the synthetic
    default. The wrapped connector is used for DATA ONLY — orders never
    touch it.
    """

    def __init__(self, connector: DryRunConnector, inner: AsyncIterator[Quote]) -> None:
        self._connector = connector
        self._inner = inner

    def __aiter__(self) -> _TappedQuoteStream:
        return self

    async def __anext__(self) -> Quote:
        quote = await self._inner.__anext__()
        last = quote.last
        if last is None or last <= 0:
            last = (quote.bid + quote.ask) / 2
        if last and last > 0:
            self._connector.set_reference_price(quote.symbol, last)
        return quote


class _SimQuoteStream:
    """Round-robin random-walk quote generator for the dry-run feed."""

    def __init__(
        self, connector: DryRunConnector, symbols: list[str], interval: float
    ) -> None:
        self._connector = connector
        self._symbols = [s.upper() for s in symbols] or ["AAPL"]
        self._interval = interval
        self._idx = 0
        # Seeded PRNG — this is a price simulation, not a security primitive.
        self._rng = random.Random(1234)

    def __aiter__(self) -> _SimQuoteStream:
        return self

    async def __anext__(self) -> Quote:
        if self._interval > 0:
            await asyncio.sleep(self._interval)
        symbol = self._symbols[self._idx % len(self._symbols)]
        self._idx += 1
        base = self._connector._last_prices.get(symbol, self._connector._default_price)
        # Gentle ±0.5% random walk, floored so price stays positive.
        drift = Decimal(str(self._rng.uniform(-0.005, 0.005)))
        mid = max(base * (Decimal("1") + drift), _MIN_POSITIVE)
        self._connector.set_reference_price(symbol, mid)
        half_spread = mid * Decimal("0.0005")
        return Quote(
            symbol=symbol,
            bid=max(mid - half_spread, _MIN_POSITIVE),
            ask=mid + half_spread,
            last=mid,
            timestamp=datetime.now(tz=UTC),
        )
