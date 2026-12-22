"""Binance spot connector, for Binance's simulated environments only.

``broker.binance.environment`` selects the demo account (real-looking prices)
or the spot testnet. There is deliberately no live option yet.

What differs from a stock broker
--------------------------------
* **Balances, not positions.** Binance reports coins, with no entry price and
  no hint of who bought them. The connector rebuilds the bot's own position
  from the exchange's trade history, counting only orders whose client id
  carries :data:`_CLIENT_ID_PREFIX`. Coins bought by hand are never reported
  as positions, never count as equity and are never sold.
* **Fees come out of the coins bought.** ``filled_quantity`` is what is left to
  sell, rounded down to the lot step, and ``average_fill_price`` includes the
  fee. Trade P&L is therefore net of fees.
* **Spot can't short**, and a sell above the bot's position is refused here.
* **Stops can rest at the exchange** (``STOP_LOSS`` orders), so they work even
  while the bot is down.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode
from uuid import UUID

import httpx
import websockets

from config import Settings, get_settings
from connectors.base import (
    AuthenticationError,
    BrokerConnector,
    ConnectorCircuitBreaker,
    ConnectorError,
    MarketDataError,
    OrderRejectedError,
    RateLimitedError,
    RetryPolicy,
)
from feeds.aggregator import Bar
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
    from collections.abc import AsyncIterator, Callable, Sequence

_ZERO = Decimal("0")

# environment → (REST base URL, market stream base URL)
_ENDPOINTS = {
    "demo": ("https://demo-api.binance.com", "wss://demo-stream.binance.com"),
    "testnet": ("https://testnet.binance.vision", "wss://stream.testnet.binance.vision"),
}

# Binance allows 36 characters: this prefix plus a UUID without dashes.
_CLIENT_ID_PREFIX = "apx-"

_PAGE = 1000  # maximum rows for myTrades and allOrders
_STREAM_IDLE_SECONDS = 60.0  # tickers arrive about once a second

# Error codes, see
# https://github.com/binance/binance-spot-api-docs/blob/master/errors.md
_BAD_TIMESTAMP = -1021
_CANCEL_REJECTED = -2011
_NO_SUCH_ORDER = -2013
_ORDER_ARCHIVED = -2026
_AUTH_CODES = {-1022, -2014, -2015}
_RATE_CODES = {-1003, -1015}
_UNKNOWN_OUTCOME_CODES = {-1006, -1007}

_STATUS_MAP = {
    "NEW": OrderStatus.SUBMITTED,
    "PENDING_NEW": OrderStatus.SUBMITTED,
    "PENDING_CANCEL": OrderStatus.SUBMITTED,
    "PARTIALLY_FILLED": OrderStatus.PARTIALLY_FILLED,
    "FILLED": OrderStatus.FILLED,
    "CANCELED": OrderStatus.CANCELLED,
    "REJECTED": OrderStatus.REJECTED,
    "EXPIRED": OrderStatus.EXPIRED,
    "EXPIRED_IN_MATCH": OrderStatus.EXPIRED,
}

_TYPE_TO_BINANCE = {
    OrderType.MARKET: "MARKET",
    OrderType.LIMIT: "LIMIT",
    OrderType.STOP: "STOP_LOSS",
    OrderType.STOP_LIMIT: "STOP_LOSS_LIMIT",
}
_TYPE_FROM_BINANCE = {v: k for k, v in _TYPE_TO_BINANCE.items()}

_TIF_TO_BINANCE = {
    TimeInForce.DAY: "GTC",  # the market never closes
    TimeInForce.GTC: "GTC",
    TimeInForce.IOC: "IOC",
    TimeInForce.FOK: "FOK",
}


class _ApiError(ConnectorError):
    """A request Binance refused, with its error code."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"Binance error {code}: {message}")
        self.code = code


@dataclass(slots=True, frozen=True)
class _SymbolRules:
    base: str
    quote: str
    step: Decimal
    tick: Decimal
    order_types: frozenset[str]


@dataclass(slots=True)
class _OwnOrder:
    """What the trades of one bot order add up to."""

    side: Side
    opened_at: datetime
    last_trade_at: datetime
    quantity: Decimal = _ZERO
    quote: Decimal = _ZERO
    base_fee: Decimal = _ZERO
    quote_fee: Decimal = _ZERO

    def sellable(self, step: Decimal) -> Decimal:
        return _floor(self.quantity - self.base_fee, step)

    def average_price(self) -> Decimal:
        """Price per coin, fees included."""
        if self.side == Side.BUY:
            return (self.quote + self.quote_fee) / (self.quantity - self.base_fee)
        return (self.quote - self.quote_fee) / self.quantity


@dataclass(slots=True)
class _TradeLedger:
    """The bot's own fills on one symbol."""

    cursor: int = 0
    seen: set[int] = field(default_factory=set)
    own: dict[int, _OwnOrder] = field(default_factory=dict)
    known_orders: dict[int, bool] = field(default_factory=dict)  # order id → is the bot's


@dataclass(slots=True, frozen=True)
class _Holding:
    quantity: Decimal
    average_price: Decimal
    opened_at: datetime


class BinanceConnector(BrokerConnector):
    """Spot trading against Binance's demo account or testnet."""

    name = "binance"
    supports_short = False
    native_stops = True
    quantity_decimals = 8

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        retry: RetryPolicy | None = None,
        breaker: ConnectorCircuitBreaker | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        ws_connect: Callable[..., Any] = websockets.connect,
    ) -> None:
        cfg = settings or get_settings()
        super().__init__(
            retry=retry or RetryPolicy(**cfg.broker.retry.model_dump()),
            breaker=breaker
            or ConnectorCircuitBreaker(**cfg.broker.circuit_breaker.model_dump()),
            heartbeat_interval_seconds=cfg.broker.heartbeat_interval_seconds,
        )
        self._environment = cfg.broker.binance.environment
        self._quote_asset = cfg.broker.binance.quote_asset
        self._rest_url, self._stream_url = _ENDPOINTS[self._environment]
        self._api_key = cfg.binance_api_key.get_secret_value()
        self._api_secret = cfg.binance_api_secret.get_secret_value()
        self._symbols = _configured_symbols(cfg)
        self._transport = transport
        self._ws_connect = ws_connect

        self._http: httpx.AsyncClient | None = None
        self._clock_offset_ms = 0
        self._blocked_until = 0.0
        self._rules: dict[str, _SymbolRules] = {}
        self._order_symbol: dict[UUID, str] = {}
        self._ledgers: dict[str, _TradeLedger] = {}
        self._ledger_lock = asyncio.Lock()
        self._high_water_mark = _ZERO

    # ---- lifecycle ------------------------------------------------------

    async def connect(self) -> None:
        if self._connected:
            return
        if not self._api_key or not self._api_secret:
            raise AuthenticationError(
                "Binance credentials missing: set BINANCE_API_KEY / BINANCE_API_SECRET"
            )
        self._http = httpx.AsyncClient(
            base_url=self._rest_url,
            headers={"X-MBX-APIKEY": self._api_key},
            timeout=10.0,
            transport=self._transport,
        )
        try:
            await self._guarded_call("connect.time", self._sync_clock)
            await self._guarded_call("connect.rules", self._load_rules)
            await self._guarded_call("connect.account", self._fetch_account)
        except Exception:
            await self.disconnect()
            raise
        self._connected = True
        self._log.info(
            "binance.connected", environment=self._environment, symbols=self._symbols
        )

    async def disconnect(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None
        self._connected = False

    # ---- orders ---------------------------------------------------------

    async def place_order(self, order: Order) -> Order:
        return await self._guarded_call("place_order", lambda: self._submit(order))

    async def cancel_order(self, broker_order_id: str) -> bool:
        """Cancel an open order. False when it was no longer open."""
        symbol, _, order_id = broker_order_id.partition(":")

        async def _do() -> bool:
            try:
                await self._signed(
                    "DELETE", "/api/v3/order", {"symbol": symbol, "orderId": order_id}
                )
            except _ApiError as exc:
                if exc.code in {_CANCEL_REJECTED, _NO_SUCH_ORDER}:
                    return False
                raise
            return True

        return await self._guarded_call("cancel_order", _do)

    async def get_order_by_client_id(self, client_order_id: UUID) -> Order | None:
        return await self._guarded_call(
            "get_order_by_client_id", lambda: self._find_order(client_order_id)
        )

    async def _submit(self, order: Order) -> Order:
        # Checked on every attempt: after a timeout the order may be live, and
        # Binance accepts a client id again once its first order has filled.
        existing = await self._find_order(order.client_order_id, symbol=order.symbol)
        if existing is not None:
            return _merge(order, existing)

        rules = self._rules_for(order.symbol)
        quantity = _floor(order.quantity, rules.step)
        if quantity <= 0:
            raise OrderRejectedError(order.client_order_id, "quantity below the lot step")
        if order.side == Side.SELL:
            holding = await self._holding(order.symbol)
            held = holding.quantity if holding else _ZERO
            if quantity > held:
                raise OrderRejectedError(
                    order.client_order_id, f"sell of {quantity} exceeds the bot's {held}"
                )

        binance_type = _TYPE_TO_BINANCE[order.order_type]
        if binance_type not in rules.order_types:
            raise OrderRejectedError(
                order.client_order_id,
                f"{binance_type} not allowed on {order.symbol}, "
                f"only {', '.join(sorted(rules.order_types))}",
            )
        params: dict[str, str] = {
            "symbol": order.symbol,
            "side": order.side.value.upper(),
            "type": binance_type,
            "quantity": f"{quantity:f}",
            "newClientOrderId": _client_id(order.client_order_id),
            "newOrderRespType": "FULL",
        }
        if order.limit_price is not None:
            params["price"] = f"{_floor(order.limit_price, rules.tick):f}"
            params["timeInForce"] = _TIF_TO_BINANCE[order.time_in_force]
        if order.stop_price is not None:
            params["stopPrice"] = f"{_floor(order.stop_price, rules.tick):f}"

        try:
            raw = await self._signed("POST", "/api/v3/order", params)
        except _ApiError as exc:
            raise OrderRejectedError(order.client_order_id, str(exc)) from exc
        self._order_symbol[order.client_order_id] = order.symbol
        return _merge(order, await self._to_order(raw))

    async def _find_order(
        self, client_order_id: UUID, *, symbol: str | None = None
    ) -> Order | None:
        # Binance needs the symbol. After a restart it is unknown, so try all.
        known = symbol or self._order_symbol.get(client_order_id)
        for candidate in [known] if known else self._symbols:
            try:
                raw = await self._signed(
                    "GET",
                    "/api/v3/order",
                    {"symbol": candidate, "origClientOrderId": _client_id(client_order_id)},
                )
            except _ApiError as exc:
                if exc.code in {_NO_SUCH_ORDER, _ORDER_ARCHIVED}:
                    continue
                raise
            self._order_symbol[client_order_id] = candidate
            return await self._to_order(raw)
        return None

    async def _to_order(self, raw: dict[str, Any]) -> Order:
        symbol, order_id = str(raw["symbol"]), int(raw["orderId"])
        executed = Decimal(raw["executedQty"])
        self._ledger(symbol).known_orders[order_id] = True
        filled, average, filled_at = _ZERO, None, None
        if executed > 0:
            await self._sync_trades(symbol)
            own = self._ledger(symbol).own.get(order_id)
            if own is None or own.quantity != executed:
                # The trade list can trail the order by a moment. Settling now
                # would record the wrong quantity, so let the caller retry.
                raise ConnectorError(f"trades of order {symbol}:{order_id} not available yet")
            filled = own.sellable(self._rules_for(symbol).step)
            average, filled_at = own.average_price(), own.last_trade_at
        submitted_ms = raw.get("time") or raw.get("transactTime")
        stop_price = Decimal(raw.get("stopPrice") or 0)
        limit_price = Decimal(raw.get("price") or 0)
        return Order(
            client_order_id=UUID(
                (raw.get("origClientOrderId") or raw["clientOrderId"]).removeprefix(
                    _CLIENT_ID_PREFIX
                )
            ),
            broker_order_id=f"{symbol}:{order_id}",
            symbol=symbol,
            side=Side(str(raw["side"]).lower()),
            order_type=_TYPE_FROM_BINANCE[raw["type"]],
            quantity=Decimal(raw["origQty"]),
            limit_price=limit_price if limit_price > 0 else None,
            stop_price=stop_price if stop_price > 0 else None,
            status=_STATUS_MAP[raw["status"]],
            filled_quantity=filled,
            average_fill_price=average,
            submitted_at=_from_ms(submitted_ms) if submitted_ms else None,
            filled_at=filled_at,
        )

    # ---- account --------------------------------------------------------

    async def get_positions(self) -> list[Position]:
        return await self._guarded_call("get_positions", self._fetch_positions)

    async def get_equity(self) -> AccountSnapshot:
        return await self._guarded_call("get_equity", self._fetch_account)

    async def _fetch_positions(self, balances: dict[str, Decimal] | None = None) -> list[Position]:
        holdings = {s: await self._holding(s) for s in self._symbols}
        held = {s: h for s, h in holdings.items() if h is not None}
        if not held:
            return []
        if balances is None:
            balances, _ = await self._balances()
        prices = await self._prices(list(held))
        positions: list[Position] = []
        for symbol, holding in held.items():
            rules = self._rules_for(symbol)
            # Coins may have been sold or withdrawn by hand.
            quantity = min(holding.quantity, _floor(balances.get(rules.base, _ZERO), rules.step))
            if quantity <= 0:
                continue
            price = prices[symbol]
            positions.append(
                Position(
                    symbol=symbol,
                    quantity=quantity,
                    average_entry_price=holding.average_price,
                    current_price=price,
                    unrealized_pnl=(price - holding.average_price) * quantity,
                    opened_at=holding.opened_at,
                )
            )
        return positions

    async def _fetch_account(self) -> AccountSnapshot:
        """Equity the bot can use: the quote currency plus its own positions."""
        balances, free = await self._balances()
        cash = balances.get(self._quote_asset, _ZERO)
        positions = await self._fetch_positions(balances)
        # AccountSnapshot needs a positive equity; an empty account sizes to zero.
        equity = max(
            cash + sum((p.market_value for p in positions), _ZERO), Decimal("0.01")
        )
        self._high_water_mark = max(self._high_water_mark, equity)
        return AccountSnapshot(
            equity=equity,
            cash=cash,
            buying_power=free.get(self._quote_asset, _ZERO),
            portfolio_value=equity,
            high_water_mark=self._high_water_mark,
            as_of=datetime.now(tz=UTC),
        )

    async def _balances(self) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
        """(total, free) amount per asset."""
        raw = await self._signed("GET", "/api/v3/account", {"omitZeroBalances": "true"})
        free = {b["asset"]: Decimal(b["free"]) for b in raw["balances"]}
        total = {b["asset"]: free[b["asset"]] + Decimal(b["locked"]) for b in raw["balances"]}
        return total, free

    async def _prices(self, symbols: Sequence[str]) -> dict[str, Decimal]:
        raw = await self._public(
            "/api/v3/ticker/price", {"symbols": json.dumps(list(symbols), separators=(",", ":"))}
        )
        return {row["symbol"]: Decimal(row["price"]) for row in raw}

    # ---- the bot's own trades -------------------------------------------

    def _ledger(self, symbol: str) -> _TradeLedger:
        return self._ledgers.setdefault(symbol, _TradeLedger())

    async def _holding(self, symbol: str) -> _Holding | None:
        await self._sync_trades(symbol)
        step = self._rules_for(symbol).step
        quantity, cost, opened_at = _ZERO, _ZERO, None
        for _, own in sorted(self._ledger(symbol).own.items(), key=lambda i: i[1].last_trade_at):
            if own.side == Side.BUY:
                if quantity == 0:
                    opened_at = own.opened_at
                bought = own.sellable(step)
                quantity += bought
                cost += bought * own.average_price()
            else:
                sold = min(own.quantity, quantity)
                cost -= cost * sold / quantity if quantity else _ZERO
                quantity -= sold
        if quantity <= 0 or opened_at is None:
            return None
        return _Holding(quantity=quantity, average_price=cost / quantity, opened_at=opened_at)

    async def _sync_trades(self, symbol: str) -> None:
        """Add the symbol's new trades to its ledger."""
        async with self._ledger_lock:
            ledger = self._ledger(symbol)
            while True:
                page = await self._signed(
                    "GET",
                    "/api/v3/myTrades",
                    {"symbol": symbol, "fromId": str(ledger.cursor), "limit": str(_PAGE)},
                )
                unknown = {int(t["orderId"]) for t in page} - ledger.known_orders.keys()
                if unknown:
                    await self._identify_orders(symbol, unknown)
                for trade in page:
                    await self._ingest_trade(symbol, trade)
                if len(page) < _PAGE:
                    return

    async def _identify_orders(self, symbol: str, order_ids: set[int]) -> None:
        """Find out which orders were sent by the bot, from their client id."""
        ledger = self._ledger(symbol)
        cursor, last = min(order_ids), max(order_ids)
        while cursor <= last:
            page = await self._signed(
                "GET",
                "/api/v3/allOrders",
                {"symbol": symbol, "orderId": str(cursor), "limit": str(_PAGE)},
            )
            for raw in page:
                ledger.known_orders[int(raw["orderId"])] = str(raw["clientOrderId"]).startswith(
                    _CLIENT_ID_PREFIX
                )
            if len(page) < _PAGE:
                break
            cursor = int(page[-1]["orderId"]) + 1
        missing = order_ids - ledger.known_orders.keys()
        if missing:
            raise ConnectorError(f"{symbol} orders {sorted(missing)} not available yet")

    async def _ingest_trade(self, symbol: str, trade: dict[str, Any]) -> None:
        ledger = self._ledger(symbol)
        trade_id, order_id = int(trade["id"]), int(trade["orderId"])
        if trade_id in ledger.seen:
            return
        if ledger.known_orders[order_id]:
            rules = self._rules_for(symbol)
            fee, fee_asset = Decimal(trade["commission"]), trade["commissionAsset"]
            quote_fee = _ZERO
            if fee_asset == rules.quote:
                quote_fee = fee
            elif fee_asset != rules.base and fee > 0:  # discounted fees, paid in BNB
                pair = f"{fee_asset}{rules.quote}"
                quote_fee = fee * (await self._prices([pair]))[pair]
            at = _from_ms(trade["time"])
            own = ledger.own.get(order_id)
            if own is None:
                own = ledger.own[order_id] = _OwnOrder(
                    side=Side.BUY if trade["isBuyer"] else Side.SELL,
                    opened_at=at,
                    last_trade_at=at,
                )
            own.quantity += Decimal(trade["qty"])
            own.quote += Decimal(trade["quoteQty"])
            own.base_fee += fee if fee_asset == rules.base else _ZERO
            own.quote_fee += quote_fee
            own.last_trade_at = at
        ledger.seen.add(trade_id)
        ledger.cursor = max(ledger.cursor, trade_id + 1)

    # ---- market data ----------------------------------------------------

    async def get_historical_bars(self, symbol: str, limit: int = 60) -> list[Any]:
        """Last ``limit`` closed 1-minute bars. Volume is the trade count, as
        in :class:`feeds.aggregator.OHLCVAggregator`."""

        async def _do() -> list[Any]:
            rows: list[Any] = await self._public(
                "/api/v3/klines",
                {"symbol": symbol, "interval": "1m", "limit": str(limit + 1)},
            )
            return rows

        rows = await self._guarded_call("get_historical_bars", _do)
        now_ms = self._now_ms()
        return [
            Bar(
                symbol=symbol,
                open=Decimal(r[1]),
                high=Decimal(r[2]),
                low=Decimal(r[3]),
                close=Decimal(r[4]),
                volume=int(r[8]),
                bucket_start=_from_ms(r[0]),
                bucket_end=_from_ms(int(r[6]) + 1),
            )
            for r in rows
            if int(r[6]) < now_ms  # the last one is usually still open
        ][-limit:]

    def stream_prices(self, symbols: Sequence[str]) -> AsyncIterator[Quote]:
        if not symbols:
            raise MarketDataError("stream_prices requires at least one symbol")
        return self._stream([s.upper() for s in symbols])

    async def _stream(self, symbols: list[str]) -> AsyncIterator[Quote]:
        """Quotes, about one a second per symbol. Reconnects forever: Binance
        closes every connection after 24 hours."""
        streams = "/".join(f"{s.lower()}@ticker" for s in symbols)
        url = f"{self._stream_url}/stream?streams={streams}"
        backoff = self._retry.initial_backoff_seconds
        while True:
            try:
                async with self._ws_connect(url) as ws:
                    self._log.info("binance.stream_connected", symbols=symbols)
                    while True:
                        message = await asyncio.wait_for(ws.recv(), _STREAM_IDLE_SECONDS)
                        backoff = self._retry.initial_backoff_seconds
                        quote = _to_quote(json.loads(message).get("data", {}))
                        if quote is not None:
                            yield quote
            except (OSError, TimeoutError, websockets.WebSocketException) as exc:
                self._log.warning(
                    "binance.stream_reconnecting", error=repr(exc), wait_s=backoff
                )
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, self._retry.max_backoff_seconds)

    # ---- HTTP -----------------------------------------------------------

    async def _load_rules(self) -> None:
        raw = await self._public(
            "/api/v3/exchangeInfo",
            {"symbols": json.dumps(self._symbols, separators=(",", ":"))},
        )
        for info in raw["symbols"]:
            filters = {f["filterType"]: f for f in info["filters"]}
            self._rules[info["symbol"]] = _SymbolRules(
                base=info["baseAsset"],
                quote=info["quoteAsset"],
                step=Decimal(filters["LOT_SIZE"]["stepSize"]).normalize(),
                tick=Decimal(filters["PRICE_FILTER"]["tickSize"]).normalize(),
                order_types=frozenset(info["orderTypes"]),
            )
        for symbol in self._symbols:
            if self._rules_for(symbol).quote != self._quote_asset:
                raise ConnectorError(f"{symbol} is not quoted in {self._quote_asset}")

    def _rules_for(self, symbol: str) -> _SymbolRules:
        try:
            return self._rules[symbol]
        except KeyError:
            raise ConnectorError(f"{symbol} is not a configured Binance symbol") from None

    async def _sync_clock(self) -> None:
        raw = await self._public("/api/v3/time", {})
        self._clock_offset_ms = int(raw["serverTime"]) - int(time.time() * 1000)

    def _now_ms(self) -> int:
        return int(time.time() * 1000) + self._clock_offset_ms

    async def _public(self, path: str, params: dict[str, str]) -> Any:
        return await self._request("GET", path, urlencode(params))

    async def _signed(self, method: str, path: str, params: dict[str, str]) -> Any:
        query = urlencode({**params, "timestamp": str(self._now_ms())})
        signature = hmac.new(
            self._api_secret.encode(), query.encode(), hashlib.sha256
        ).hexdigest()
        return await self._request(method, path, f"{query}&signature={signature}")

    async def _request(self, method: str, path: str, query: str) -> Any:
        if self._http is None:
            raise ConnectorError("Binance client not initialised: call connect() first")
        wait = self._blocked_until - time.monotonic()
        if wait > 0:
            # Insisting during a rate limit gets the IP banned.
            raise RateLimitedError(f"Binance rate limit: {wait:.0f}s left")
        try:
            response = await self._http.request(method, f"{path}?{query}" if query else path)
        except httpx.TransportError as exc:
            raise ConnectorError(f"Binance unreachable: {exc!r}") from exc
        if response.is_success:
            return response.json()
        raise await self._error_from(response)

    async def _error_from(self, response: httpx.Response) -> ConnectorError:
        status = response.status_code
        try:
            body = response.json()
            code, message = int(body["code"]), str(body["msg"])
        except (ValueError, KeyError, TypeError):
            code, message = 0, response.text[:200]

        if status in {418, 429} or code in _RATE_CODES:
            retry_after = float(response.headers.get("Retry-After") or 10)
            self._blocked_until = time.monotonic() + retry_after
            return RateLimitedError(f"Binance rate limit, retry in {retry_after:.0f}s")
        if status == 451:
            return AuthenticationError(
                "Binance does not serve this server's location (HTTP 451): "
                "host the bot in another region"
            )
        if status == 401 or code in _AUTH_CODES:
            return AuthenticationError(f"Binance rejected the API key: {message}")
        if status == 403 or status >= 500 or code in _UNKNOWN_OUTCOME_CODES:
            # The request may have gone through: retries look the order up first.
            return ConnectorError(f"Binance HTTP {status}: {message}")
        if code == _BAD_TIMESTAMP:
            await self._sync_clock()
            return ConnectorError(f"clock out of sync, corrected: {message}")
        return _ApiError(code, message)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _configured_symbols(cfg: Settings) -> list[str]:
    symbols = list(cfg.data_feeds.symbols)
    for strategy in cfg.strategies.values():
        if strategy.enabled:
            symbols += (strategy.model_extra or {}).get("symbols", [])
    return sorted({s.upper() for s in symbols})


def _client_id(client_order_id: UUID) -> str:
    return f"{_CLIENT_ID_PREFIX}{client_order_id.hex}"


def _floor(value: Decimal, step: Decimal) -> Decimal:
    if step <= 0:
        return value
    return (value / step).to_integral_value(rounding=ROUND_DOWN) * step


def _from_ms(value: Any) -> datetime:
    return datetime.fromtimestamp(int(value) / 1000, tz=UTC)


def _merge(order: Order, found: Order) -> Order:
    """The engine's order, updated with what the exchange says about it."""
    return order.model_copy(
        update={
            "broker_order_id": found.broker_order_id,
            "status": found.status,
            "filled_quantity": found.filled_quantity,
            "average_fill_price": found.average_fill_price,
            "submitted_at": found.submitted_at,
            "filled_at": found.filled_at,
            "updated_at": datetime.now(tz=UTC),
        }
    )


def _to_quote(data: dict[str, Any]) -> Quote | None:
    if data.get("e") != "24hrTicker":
        return None
    bid, ask, last = Decimal(data["b"]), Decimal(data["a"]), Decimal(data["c"])
    if bid <= 0 or ask <= 0 or last <= 0:
        return None  # one side of the book is empty
    return Quote(symbol=data["s"], bid=bid, ask=ask, last=last, timestamp=_from_ms(data["E"]))
