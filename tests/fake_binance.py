"""A small Binance spot exchange behind an ``httpx`` transport.

It keeps balances, locks coins for resting stops, charges the 0.1% fee in the
asset received and checks signatures, as the real API does.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from decimal import Decimal as D
from typing import Any
from urllib.parse import parse_qsl

import httpx

KEY, SECRET = "key", "secret"
FEE = D("0.001")
STEPS = {"BTCUSDT": D("0.00001"), "ETHUSDT": D("0.0001"), "SOLUSDT": D("0.001")}


class FakeBinance:
    def __init__(self) -> None:
        self.prices = {"BTCUSDT": D("100000"), "ETHUSDT": D("4000"), "SOLUSDT": D("200")}
        self.free = {"USDT": D("10000"), "BTC": D(0), "ETH": D(0), "SOL": D(0)}
        self.locked = dict.fromkeys(self.free, D(0))
        self.orders: list[dict[str, Any]] = []
        self.trades: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str]] = []
        self.lose_next_response = False  # the order lands, the answer doesn't
        self.hide_trades = 0  # how many myTrades calls still miss the last trade
        self.fail_with: list[httpx.Response] = []
        self.down = False
        self.klines: list[list[Any]] = []

    # ---- exchange -------------------------------------------------------

    def set_price(self, symbol: str, price: str) -> None:
        self.prices[symbol] = D(price)
        for order in self.orders:
            if (
                order["symbol"] == symbol
                and order["status"] == "NEW"
                and self.prices[symbol] <= D(order["stopPrice"])
            ):
                self.locked[_base(symbol)] -= D(order["origQty"])
                self.free[_base(symbol)] += D(order["origQty"])
                self._fill(order)

    def order(
        self, symbol: str, side: str, qty: str, *, cid: str = "web_manual", **extra: str
    ) -> dict[str, Any]:
        order = {
            "symbol": symbol,
            "orderId": len(self.orders) + 1,
            "clientOrderId": cid,
            "side": side,
            "type": extra.get("type", "MARKET"),
            "price": extra.get("price", "0.00"),
            "stopPrice": extra.get("stopPrice", "0.00"),
            "origQty": qty,
            "executedQty": "0",
            "status": "NEW",
            "time": int(time.time() * 1000),
        }
        self.orders.append(order)
        if order["type"] == "MARKET":
            self._fill(order)
        else:
            self.free[_base(symbol)] -= D(qty)
            self.locked[_base(symbol)] += D(qty)
        return order

    def _fill(self, order: dict[str, Any]) -> None:
        symbol, qty = order["symbol"], D(order["origQty"])
        base, quote = _base(symbol), qty * self.prices[symbol]
        buy = order["side"] == "BUY"
        fee = (qty if buy else quote) * FEE
        self.free[base] += qty - fee if buy else -qty
        self.free["USDT"] += -quote if buy else quote - fee
        order |= {"status": "FILLED", "executedQty": str(qty)}
        self.trades.append(
            {
                "symbol": symbol,
                "id": len(self.trades) + 1,
                "orderId": order["orderId"],
                "price": str(self.prices[symbol]),
                "qty": str(qty),
                "quoteQty": str(quote),
                "commission": str(fee),
                "commissionAsset": base if buy else "USDT",
                "time": int(time.time() * 1000),
                "isBuyer": buy,
            }
        )

    # ---- HTTP -----------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v3/")
        self.calls.append((request.method, path))
        if self.down:
            raise httpx.ConnectError("offline")
        if self.fail_with:
            return self.fail_with.pop(0)
        query = request.url.query.decode()
        params = dict(parse_qsl(query))
        if path in {"order", "allOrders", "myTrades", "account"}:
            payload, _, signature = query.rpartition("&signature=")
            expected = hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()
            assert signature == expected
            assert request.headers["X-MBX-APIKEY"] == KEY
            assert abs(int(params["timestamp"]) - time.time() * 1000) < 5000
        return getattr(self, f"_{request.method.lower()}_{path.replace('/', '_')}")(params)

    def _get_time(self, _: dict[str, str]) -> httpx.Response:
        return _ok({"serverTime": int(time.time() * 1000)})

    def _get_exchangeInfo(self, params: dict[str, str]) -> httpx.Response:  # noqa: N802
        return _ok(
            {
                "symbols": [
                    {
                        "symbol": s,
                        "baseAsset": _base(s),
                        "quoteAsset": "USDT",
                        "orderTypes": ["LIMIT", "MARKET", "STOP_LOSS"],
                        "filters": [
                            {"filterType": "LOT_SIZE", "stepSize": f"{STEPS[s]:.8f}"},
                            {"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
                        ],
                    }
                    for s in json.loads(params["symbols"])
                ]
            }
        )

    def _get_account(self, _: dict[str, str]) -> httpx.Response:
        return _ok(
            {
                "balances": [
                    {"asset": a, "free": str(self.free[a]), "locked": str(self.locked[a])}
                    for a in self.free
                    if self.free[a] or self.locked[a]
                ]
            }
        )

    def _get_ticker_price(self, params: dict[str, str]) -> httpx.Response:
        return _ok(
            [{"symbol": s, "price": str(self.prices[s])} for s in json.loads(params["symbols"])]
        )

    def _get_klines(self, _: dict[str, str]) -> httpx.Response:
        return _ok(self.klines)

    def _get_myTrades(self, params: dict[str, str]) -> httpx.Response:  # noqa: N802
        rows = [
            t
            for t in self.trades
            if t["symbol"] == params["symbol"] and t["id"] >= int(params["fromId"])
        ]
        if self.hide_trades:
            self.hide_trades -= 1
            rows = rows[:-1]
        return _ok(rows[: int(params["limit"])])

    def _get_allOrders(self, params: dict[str, str]) -> httpx.Response:  # noqa: N802
        rows = [
            o
            for o in self.orders
            if o["symbol"] == params["symbol"] and o["orderId"] >= int(params["orderId"])
        ]
        return _ok(rows[: int(params["limit"])])

    def _get_order(self, params: dict[str, str]) -> httpx.Response:
        for o in reversed(self.orders):
            if (o["symbol"], o["clientOrderId"]) == (
                params["symbol"],
                params["origClientOrderId"],
            ):
                return _ok(o)
        return _error(-2013, "Order does not exist.")

    def _post_order(self, params: dict[str, str]) -> httpx.Response:
        symbol, qty = params["symbol"], D(params["quantity"])
        assert qty % STEPS[symbol] == 0
        assert len(params["newClientOrderId"]) <= 36
        available = (
            self.free["USDT"] / self.prices[symbol]
            if params["side"] == "BUY"
            else self.free[_base(symbol)]
        )
        if qty > available:
            return _error(-2010, "Account has insufficient balance for requested action.")
        if params["type"] == "STOP_LOSS" and self.prices[symbol] <= D(params["stopPrice"]):
            return _error(-2010, "Stop price would trigger immediately.")
        order = self.order(
            symbol,
            params["side"],
            params["quantity"],
            cid=params["newClientOrderId"],
            type=params["type"],
            stopPrice=params.get("stopPrice", "0.00"),
        )
        if self.lose_next_response:
            self.lose_next_response = False
            raise httpx.ReadTimeout("lost")
        return _ok(order)

    def _delete_order(self, params: dict[str, str]) -> httpx.Response:
        order = self.orders[int(params["orderId"]) - 1]
        if order["status"] != "NEW":
            return _error(-2011, "Unknown order sent.")
        order["status"] = "CANCELED"
        self.locked[_base(order["symbol"])] -= D(order["origQty"])
        self.free[_base(order["symbol"])] += D(order["origQty"])
        return _ok(order)


def _base(symbol: str) -> str:
    return symbol.removesuffix("USDT")


def _ok(body: Any) -> httpx.Response:
    return httpx.Response(200, json=body)


def _error(code: int, message: str) -> httpx.Response:
    return httpx.Response(400, json={"code": code, "msg": message})
