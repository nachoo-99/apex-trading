"""Alpaca paper-trading connector.

The Alpaca integration satisfies :class:`BrokerConnector` using the official
``alpaca-py`` SDK. Paper trading is the default — live trading requires
flipping ``broker.alpaca.paper: false`` in ``config/settings.yaml`` AND
supplying live API credentials.

Key responsibilities beyond the ABC contract
--------------------------------------------
* **Idempotency** — :meth:`get_order_by_client_id` probes Alpaca's
  ``/orders:by_client_order_id`` endpoint so the execution engine can detect
  duplicates after a crash/restart.
* **Price streaming** — :meth:`stream_prices` wraps ``StockDataStream`` into
  a standard async iterator yielding :class:`models.Quote`.
* **Error mapping** — Alpaca REST errors (422, 429, 401) are translated into
  the ``ConnectorError`` hierarchy so the risk/execution layers never touch
  vendor exceptions.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

import structlog

from config import Settings, get_settings
from connectors.base import (
    AuthenticationError,
    BrokerConnector,
    ConnectorCircuitBreaker,
    ConnectorError,
    DuplicateOrderError,
    MarketDataError,
    OrderRejectedError,
    RateLimitedError,
    RetryPolicy,
)
from models import (
    AccountSnapshot,
    Order,
    OrderStatus,
    OrderType,
    Position,
    Quote,
    Side,
    TimeInForce,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Lazy SDK import
# ---------------------------------------------------------------------------
# The SDK pulls in websockets + a chunk of crypto deps. We keep the import
# deferred so the connector module is importable in environments (CI, docs
# build) where ``alpaca-py`` is not installed.


def _import_sdk() -> dict[str, Any]:
    try:
        from alpaca.common.exceptions import APIError  # type: ignore[import-not-found]
        from alpaca.data.live import StockDataStream  # type: ignore[import-not-found]
        from alpaca.trading.client import TradingClient  # type: ignore[import-not-found]
        from alpaca.trading.enums import (  # type: ignore[import-not-found]
            OrderSide as AlpacaSide,
        )
        from alpaca.trading.enums import (
            OrderStatus as AlpacaOrderStatus,
        )
        from alpaca.trading.enums import (
            TimeInForce as AlpacaTif,
        )
        from alpaca.trading.requests import (  # type: ignore[import-not-found]
            GetOrdersRequest,
            LimitOrderRequest,
            MarketOrderRequest,
            StopLimitOrderRequest,
            StopOrderRequest,
        )
    except ImportError as exc:  # pragma: no cover - exercised in CI w/o SDK
        raise ConnectorError(
            "alpaca-py not installed — run `pip install apex-trading[broker]`"
        ) from exc

    return {
        "APIError": APIError,
        "StockDataStream": StockDataStream,
        "TradingClient": TradingClient,
        "AlpacaSide": AlpacaSide,
        "AlpacaOrderStatus": AlpacaOrderStatus,
        "AlpacaTif": AlpacaTif,
        "GetOrdersRequest": GetOrdersRequest,
        "LimitOrderRequest": LimitOrderRequest,
        "MarketOrderRequest": MarketOrderRequest,
        "StopLimitOrderRequest": StopLimitOrderRequest,
        "StopOrderRequest": StopOrderRequest,
    }


# ---------------------------------------------------------------------------
# Mapping helpers
# ---------------------------------------------------------------------------


_STATUS_MAP: dict[str, OrderStatus] = {
    "new": OrderStatus.SUBMITTED,
    "accepted": OrderStatus.SUBMITTED,
    "pending_new": OrderStatus.PENDING,
    "partially_filled": OrderStatus.PARTIALLY_FILLED,
    "filled": OrderStatus.FILLED,
    "done_for_day": OrderStatus.EXPIRED,
    "canceled": OrderStatus.CANCELLED,
    "expired": OrderStatus.EXPIRED,
    "rejected": OrderStatus.REJECTED,
}


def _as_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


def _map_status(alpaca_status: Any) -> OrderStatus:
    key = getattr(alpaca_status, "value", alpaca_status)
    return _STATUS_MAP.get(str(key).lower(), OrderStatus.SUBMITTED)


# ---------------------------------------------------------------------------
# Connector
# ---------------------------------------------------------------------------


class AlpacaConnector(BrokerConnector):
    """Alpaca US-equities broker connector."""

    name = "alpaca"

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        retry: RetryPolicy | None = None,
        breaker: ConnectorCircuitBreaker | None = None,
    ) -> None:
        cfg = settings or get_settings()
        self._settings = cfg
        self._paper = cfg.broker.alpaca.paper
        self._api_key = cfg.alpaca_api_key.get_secret_value()
        self._api_secret = cfg.alpaca_api_secret.get_secret_value()

        policy = retry or RetryPolicy(
            max_attempts=cfg.broker.retry.max_attempts,
            initial_backoff_seconds=cfg.broker.retry.initial_backoff_seconds,
            max_backoff_seconds=cfg.broker.retry.max_backoff_seconds,
        )
        cb = breaker or ConnectorCircuitBreaker(
            failure_threshold=cfg.broker.circuit_breaker.failure_threshold,
            recovery_seconds=cfg.broker.circuit_breaker.recovery_seconds,
        )
        super().__init__(
            retry=policy,
            breaker=cb,
            heartbeat_interval_seconds=cfg.broker.heartbeat_interval_seconds,
        )

        self._sdk: dict[str, Any] | None = None
        self._trading_client: Any | None = None
        self._stream: Any | None = None

    # ---- lifecycle ------------------------------------------------------

    async def connect(self) -> None:
        if self._connected:
            return
        if not self._api_key or not self._api_secret:
            raise AuthenticationError("Alpaca credentials missing — set ALPACA_API_KEY / ALPACA_API_SECRET")

        self._sdk = _import_sdk()
        self._trading_client = self._sdk["TradingClient"](
            api_key=self._api_key,
            secret_key=self._api_secret,
            paper=self._paper,
        )
        # Smoke test that creds are valid.
        await self._guarded_call("connect.account", self._fetch_account)
        self._connected = True
        self._log.info(
            "alpaca.connected",
            mode="paper" if self._paper else "live",
        )

    async def disconnect(self) -> None:
        if self._stream is not None:
            try:
                await self._stream.stop_ws()
            except Exception as exc:
                self._log.warning("alpaca.stream_stop_failed", error=str(exc))
            self._stream = None
        self._trading_client = None
        self._connected = False
        self._log.info("alpaca.disconnected")

    # ---- APEX methods ---------------------------------------------------

    async def place_order(self, order: Order) -> Order:
        async def _do() -> Order:
            return await self._submit(order)

        return await self._guarded_call("place_order", _do)

    async def cancel_order(self, broker_order_id: str) -> bool:
        async def _do() -> bool:
            client = self._require_client()
            await asyncio.to_thread(client.cancel_order_by_id, broker_order_id)
            return True

        try:
            return await self._guarded_call("cancel_order", _do)
        except ConnectorError:
            raise
        except Exception as exc:
            raise ConnectorError(f"cancel_order failed: {exc}") from exc

    async def get_positions(self) -> list[Position]:
        async def _do() -> list[Position]:
            client = self._require_client()
            raw = await asyncio.to_thread(client.get_all_positions)
            return [_to_position(p) for p in raw]

        return await self._guarded_call("get_positions", _do)

    async def get_equity(self) -> AccountSnapshot:
        return await self._guarded_call("get_equity", self._fetch_account)

    def stream_prices(self, symbols: Sequence[str]) -> AsyncIterator[Quote]:
        if not symbols:
            raise MarketDataError("stream_prices requires at least one symbol")
        return _QuoteStream(self, list(symbols))

    # ---- Optional ------------------------------------------------------

    async def get_order_by_client_id(self, client_order_id: UUID) -> Order | None:
        """Idempotency probe — returns the canonical Order or None."""

        async def _do() -> Order | None:
            client = self._require_client()
            try:
                raw = await asyncio.to_thread(
                    client.get_order_by_client_id, str(client_order_id)
                )
            except Exception as exc:
                if _is_not_found(exc):
                    return None
                raise
            return _to_order(raw)

        return await self._guarded_call("get_order_by_client_id", _do)

    async def get_historical_bars(self, symbol: str, limit: int = 60) -> list[Any]:
        """Return the last ``limit`` 1-minute bars for strategy warm-up.

        Uses Alpaca's historical data API (free IEX feed) so the feature
        windows are pre-seeded when the market opens Monday morning rather
        than waiting 20 minutes for Bollinger/RSI to fill.
        """
        try:
            from alpaca.common.enums import Sort  # type: ignore[import-not-found]
            from alpaca.data.enums import DataFeed  # type: ignore[import-not-found]
            from alpaca.data.historical import StockHistoricalDataClient  # type: ignore[import-not-found]
            from alpaca.data.requests import StockBarsRequest  # type: ignore[import-not-found]
            from alpaca.data.timeframe import TimeFrame  # type: ignore[import-not-found]
            from feeds.aggregator import Bar
        except Exception as exc:
            self._log.warning("alpaca.historical_bars_unavailable", error=str(exc))
            return []

        def _fetch() -> list[Any]:
            from datetime import timedelta

            data_client = StockHistoricalDataClient(
                api_key=self._api_key,
                secret_key=self._api_secret,
            )
            # start 7 calendar days back so weekends still return Friday's bars
            start = datetime.now(UTC) - timedelta(days=7)
            req = StockBarsRequest(
                symbol_or_symbols=symbol,
                timeframe=TimeFrame.Minute,
                limit=limit,
                start=start,
                # Newest first: the default order would return the *oldest*
                # bars of the window, a week-old price to warm up with.
                sort=Sort.DESC,
                feed=DataFeed.IEX,
            )
            bar_set = data_client.get_stock_bars(req)
            raw_bars = list(reversed(bar_set.data.get(symbol, [])))
            result = []
            for rb in raw_bars:
                ts = rb.timestamp
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=UTC)
                result.append(
                    Bar(
                        symbol=symbol,
                        open=Decimal(str(rb.open)),
                        high=Decimal(str(rb.high)),
                        low=Decimal(str(rb.low)),
                        close=Decimal(str(rb.close)),
                        volume=int(rb.volume or 0),
                        bucket_start=ts,
                        bucket_end=ts,
                    )
                )
            return result

        try:
            bars: list[Any] = await asyncio.to_thread(_fetch)
            self._log.info(
                "alpaca.historical_bars_fetched",
                symbol=symbol,
                count=len(bars),
            )
            return bars
        except Exception as exc:
            self._log.warning("alpaca.historical_bars_failed", symbol=symbol, error=str(exc))
            return []

    # ---- Internals ------------------------------------------------------

    def _require_client(self) -> Any:
        if self._trading_client is None:
            raise ConnectorError("Alpaca client not initialised — call connect() first")
        return self._trading_client

    async def _fetch_account(self) -> AccountSnapshot:
        client = self._require_client()
        try:
            raw = await asyncio.to_thread(client.get_account)
        except Exception as exc:
            _reraise(exc)
            raise  # pragma: no cover
        equity = _as_decimal(raw.equity) or Decimal("0")
        cash = _as_decimal(raw.cash) or Decimal("0")
        buying_power = _as_decimal(raw.buying_power) or Decimal("0")
        portfolio_value = _as_decimal(raw.portfolio_value) or Decimal("0")
        # Alpaca doesn't expose HWM; we persist it separately. Seed with equity
        # on first call so downstream drawdown_pct is well-defined.
        hwm = _as_decimal(getattr(raw, "last_equity", None)) or equity
        if hwm <= 0:
            hwm = equity
        return AccountSnapshot(
            equity=equity,
            cash=cash,
            buying_power=buying_power,
            portfolio_value=portfolio_value,
            high_water_mark=max(equity, hwm),
            as_of=datetime.now(tz=UTC),
        )

    async def _submit(self, order: Order) -> Order:
        sdk = self._sdk or _import_sdk()
        client = self._require_client()

        # Idempotency pre-check — do we already have this client_order_id?
        existing = await self.get_order_by_client_id(order.client_order_id)
        if existing is not None:
            self._log.warning(
                "alpaca.duplicate_client_order_id",
                client_order_id=str(order.client_order_id),
                broker_order_id=existing.broker_order_id,
            )
            return order.model_copy(
                update={
                    "broker_order_id": existing.broker_order_id,
                    "status": existing.status,
                    "filled_quantity": existing.filled_quantity,
                    "average_fill_price": existing.average_fill_price,
                    "submitted_at": existing.submitted_at,
                    "updated_at": datetime.now(tz=UTC),
                }
            )

        request = _build_request(sdk, order)
        try:
            raw = await asyncio.to_thread(client.submit_order, order_data=request)
        except Exception as exc:
            _reraise(exc, client_order_id=order.client_order_id)
            raise  # pragma: no cover

        return order.model_copy(
            update={
                "broker_order_id": str(raw.id),
                "status": _map_status(raw.status),
                "submitted_at": datetime.now(tz=UTC),
                "updated_at": datetime.now(tz=UTC),
            }
        )


# ---------------------------------------------------------------------------
# Quote stream wrapper
# ---------------------------------------------------------------------------


class _QuoteStream:
    """Wrap Alpaca's callback-based ``StockDataStream`` into an ``AsyncIterator``."""

    def __init__(self, connector: AlpacaConnector, symbols: list[str]) -> None:
        self._connector = connector
        self._symbols = symbols
        self._queue: asyncio.Queue[Quote] = asyncio.Queue(maxsize=10_000)
        self._task: asyncio.Task[None] | None = None
        self._started = False

    def __aiter__(self) -> _QuoteStream:
        return self

    async def __anext__(self) -> Quote:
        if not self._started:
            await self._start()
        return await self._queue.get()

    async def _start(self) -> None:
        sdk = self._connector._sdk or _import_sdk()
        self._connector._sdk = sdk
        stream = sdk["StockDataStream"](
            api_key=self._connector._api_key,
            secret_key=self._connector._api_secret,
        )

        async def on_quote(data: Any) -> None:
            try:
                quote = Quote(
                    symbol=str(getattr(data, "symbol", "")),
                    bid=_as_decimal(getattr(data, "bid_price", None)) or Decimal("0.01"),
                    ask=_as_decimal(getattr(data, "ask_price", None)) or Decimal("0.01"),
                    last=_as_decimal(getattr(data, "last_price", None)),
                    timestamp=getattr(data, "timestamp", None) or datetime.now(tz=UTC),
                )
            except Exception as exc:
                logger.warning("alpaca.quote_parse_failed", error=str(exc))
                return
            if self._queue.full():
                # Drop oldest to keep the feed current.
                with contextlib.suppress(asyncio.QueueEmpty):
                    self._queue.get_nowait()
            await self._queue.put(quote)

        stream.subscribe_quotes(on_quote, *self._symbols)
        self._connector._stream = stream
        self._task = asyncio.create_task(asyncio.to_thread(stream.run), name="alpaca-ws")
        self._started = True


# ---------------------------------------------------------------------------
# Conversion helpers
# ---------------------------------------------------------------------------


def _build_request(sdk: dict[str, Any], order: Order) -> Any:
    side = sdk["AlpacaSide"].BUY if order.side == Side.BUY else sdk["AlpacaSide"].SELL
    tif = _TIF_MAP[order.time_in_force](sdk)
    qty = float(order.quantity)
    common = {
        "symbol": order.symbol,
        "qty": qty,
        "side": side,
        "time_in_force": tif,
        "client_order_id": str(order.client_order_id),
    }

    match order.order_type:
        case OrderType.MARKET:
            return sdk["MarketOrderRequest"](**common)
        case OrderType.LIMIT:
            return sdk["LimitOrderRequest"](
                **common, limit_price=float(order.limit_price or 0)
            )
        case OrderType.STOP:
            return sdk["StopOrderRequest"](
                **common, stop_price=float(order.stop_price or 0)
            )
        case OrderType.STOP_LIMIT:
            return sdk["StopLimitOrderRequest"](
                **common,
                stop_price=float(order.stop_price or 0),
                limit_price=float(order.limit_price or 0),
            )


_TIF_MAP: dict[TimeInForce, Any] = {
    TimeInForce.DAY: lambda sdk: sdk["AlpacaTif"].DAY,
    TimeInForce.GTC: lambda sdk: sdk["AlpacaTif"].GTC,
    TimeInForce.IOC: lambda sdk: sdk["AlpacaTif"].IOC,
    TimeInForce.FOK: lambda sdk: sdk["AlpacaTif"].FOK,
}


def _to_order(raw: Any) -> Order:
    """Translate an Alpaca order response back into our :class:`Order`."""
    side = Side.BUY if str(raw.side).lower().endswith("buy") else Side.SELL
    return Order(
        client_order_id=UUID(str(raw.client_order_id)),
        broker_order_id=str(raw.id),
        symbol=str(raw.symbol),
        side=side,
        order_type=_ORDER_TYPE_MAP.get(str(raw.order_type).lower(), OrderType.MARKET),
        quantity=_as_decimal(raw.qty) or Decimal("0.0001"),
        limit_price=_as_decimal(getattr(raw, "limit_price", None)),
        stop_price=_as_decimal(getattr(raw, "stop_price", None)),
        time_in_force=_TIF_REV.get(str(raw.time_in_force).lower(), TimeInForce.DAY),
        status=_map_status(raw.status),
        filled_quantity=_as_decimal(getattr(raw, "filled_qty", None)) or Decimal("0"),
        average_fill_price=_as_decimal(getattr(raw, "filled_avg_price", None)),
        submitted_at=getattr(raw, "submitted_at", None),
        filled_at=getattr(raw, "filled_at", None),
    )


def _to_position(raw: Any) -> Position:
    qty = _as_decimal(raw.qty) or Decimal("0")
    avg_entry = _as_decimal(raw.avg_entry_price) or Decimal("0.01")
    current = _as_decimal(getattr(raw, "current_price", None)) or avg_entry
    unrealized = _as_decimal(getattr(raw, "unrealized_pl", None)) or Decimal("0")
    return Position(
        symbol=str(raw.symbol),
        quantity=qty,
        average_entry_price=avg_entry,
        current_price=current,
        unrealized_pnl=unrealized,
        realized_pnl=_as_decimal(getattr(raw, "realized_pl", None)) or Decimal("0"),
        opened_at=getattr(raw, "created_at", None) or datetime.now(tz=UTC),
    )


_ORDER_TYPE_MAP: dict[str, OrderType] = {
    "market": OrderType.MARKET,
    "limit": OrderType.LIMIT,
    "stop": OrderType.STOP,
    "stop_limit": OrderType.STOP_LIMIT,
}

_TIF_REV: dict[str, TimeInForce] = {
    "day": TimeInForce.DAY,
    "gtc": TimeInForce.GTC,
    "ioc": TimeInForce.IOC,
    "fok": TimeInForce.FOK,
}


# ---------------------------------------------------------------------------
# Error translation
# ---------------------------------------------------------------------------


def _is_not_found(exc: BaseException) -> bool:
    code = getattr(exc, "status_code", None)
    if code == 404:
        return True
    msg = str(exc).lower()
    return "not found" in msg or "no order found" in msg


def _reraise(exc: BaseException, *, client_order_id: UUID | None = None) -> None:
    code = getattr(exc, "status_code", None)
    msg = str(exc)

    # Alpaca embeds a business-level code in the JSON body even when the HTTP
    # status is 403. Parse it first so we don't mis-classify order rejections
    # (e.g., insufficient qty = 40310000) as authentication errors.
    try:
        alpaca_code = int(json.loads(msg).get("code", 0))
    except Exception:
        alpaca_code = 0

    # Known Alpaca order-rejection codes (not auth-related).
    if alpaca_code in {40310000, 40310001, 42210000, 42210001, 42210002}:
        raise OrderRejectedError(client_order_id, msg) from exc

    if code in {401, 403} or "unauthorized" in msg.lower():
        raise AuthenticationError(msg) from exc
    if code == 429 or "rate limit" in msg.lower():
        raise RateLimitedError(msg) from exc
    if code == 409 or "duplicate" in msg.lower() or "already exists" in msg.lower():
        raise DuplicateOrderError(msg) from exc
    if code == 422:
        raise OrderRejectedError(client_order_id, msg) from exc
    raise ConnectorError(msg) from exc
