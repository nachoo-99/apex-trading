"""Trades the account of ``cerebro/`` in Alpaca's paper account: made-up money, real orders.

The rules are the ones in ``engine.py``. They decide with the previous close and
trade near the current one, so this only acts in the last minutes of a session.

Bitcoin is bought through a fund that holds it, because Alpaca doesn't let this
account trade crypto. The rules keep looking at Bitcoin itself: the fund only exists
since 2024, and they need more history than that.

There is no setting to use a live account. The address below is the paper one, and
Alpaca refuses the keys of a live account there.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from cerebro import engine
from cerebro.engine import CASH, CRYPTO, WEIGHTS

if TYPE_CHECKING:
    from collections.abc import Callable

    Send = Callable[[str, str, dict[str, Any] | None], Any]

PAPER_URL = "https://paper-api.alpaca.markets"
# What each part is bought with, where it isn't the part itself.
BOUGHT_WITH = {CRYPTO: "IBIT"}
PARTS = {BOUGHT_WITH.get(part, part): part for part in (*WEIGHTS, CASH)}
# Before the close. Cron calls every ten minutes, so there are two chances.
WINDOW = (timedelta(minutes=3), timedelta(minutes=20))
MIN_ORDER = 10.0  # dollars: less than this isn't worth an order
CUSHION = 0.005  # of the account, left in dollars because prices move while buying
WAIT_SECONDS = 60
NOT_FOUND = 404
FINISHED = {"filled", "canceled", "expired", "rejected", "done_for_day"}


class BrokerError(Exception):
    """Alpaca refused something or didn't answer."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Account:
    cash: float
    last_equity: float  # at the previous close
    values: dict[str, float]
    quantities: dict[str, str]


def paper_send(key: str, secret: str) -> Send:
    headers = {
        "APCA-API-KEY-ID": key,
        "APCA-API-SECRET-KEY": secret,
        "Content-Type": "application/json",
    }

    def send(method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(PAPER_URL + path, data, headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:200]
            raise BrokerError(f"Alpaca respondió {exc.code}: {detail}", exc.code) from exc
        except (OSError, ValueError) as exc:
            raise BrokerError(f"Alpaca no responde: {type(exc).__name__}") from exc

    return send


class Practice:
    def __init__(self, send: Send, sleep: Callable[[float], None] = time.sleep) -> None:
        self._send = send
        self._sleep = sleep

    def session_to_trade(self) -> date | None:
        """Today, if the market is open and about to close. Knows holidays and short days."""
        clock = self._send("GET", "/v2/clock", None)
        now, close = _moment(clock["timestamp"]), _moment(clock["next_close"])
        near = WINDOW[0] <= close - now <= WINDOW[1]
        return close.date() if clock["is_open"] and near else None

    def previous_session(self, day: date) -> date:
        query = {"start": (day - timedelta(days=10)).isoformat(), "end": day.isoformat()}
        calendar = self._send("GET", "/v2/calendar?" + urllib.parse.urlencode(query), None)
        return max(d for c in calendar if (d := date.fromisoformat(c["date"])) < day)

    def account(self) -> Account:
        raw = self._send("GET", "/v2/account", None)
        values = dict.fromkeys((*WEIGHTS, CASH), 0.0)
        quantities = {}
        for position in self._send("GET", "/v2/positions", None):
            symbol = PARTS.get(position["symbol"])
            if symbol is None or float(position["qty"]) < 0:
                raise BrokerError(
                    f"la cuenta de práctica tiene {position['qty']} de {position['symbol']}, que "
                    "no es del inversor. Cerrá esa posición en Alpaca: usa la cuenta entera"
                )
            values[symbol] = float(position["market_value"])
            quantities[symbol] = position["qty"]
        return Account(
            cash=float(raw["cash"]),
            # A new account has no previous close.
            last_equity=float(raw["last_equity"] or 0) or float(raw["equity"]),
            values=values,
            quantities=quantities,
        )

    def not_available(self) -> list[str]:
        """What the investor buys and Alpaca wouldn't sell it by amount of dollars."""
        assets = [self._send("GET", f"/v2/assets/{symbol}", None) for symbol in PARTS]
        return [a["symbol"] for a in assets if not (a["tradable"] and a["fractionable"])]

    def trade(self, day: date, symbol: str, amount: float, quantity: str | None = None) -> Any:
        """Buy or sell at the market and wait for it. Returns the finished order.

        One buy and one sale of each part a day at most: the id says which one it is,
        so repeating a run finds the order it had sent instead of sending another.
        """
        side = "buy" if amount > 0 else "sell"
        bought = BOUGHT_WITH.get(symbol, symbol)
        name = f"cerebro-{day}-{bought}-{side}"
        size = {"qty": quantity} if quantity else {"notional": f"{abs(amount):.2f}"}
        order = {
            "symbol": bought,
            "side": side,
            "type": "market",
            "time_in_force": "day",
            "client_order_id": name,
        }
        sent = self._find(name)
        if sent is None:
            try:
                sent = self._send("POST", "/v2/orders", order | size)
            except BrokerError:
                # The answer may have been lost after Alpaca took the order.
                sent = self._find(name)
                if sent is None:
                    raise
        for _ in range(WAIT_SECONDS):
            if sent["status"] in FINISHED:
                return sent
            self._sleep(1)
            sent = self._send("GET", f"/v2/orders/{sent['id']}", None)
        raise BrokerError(f"la orden {name} sigue en {sent['status']}")

    def filled(self, day: date) -> list[dict[str, Any]]:
        """What this account bought and sold that day, whichever try sent it."""
        query = {"status": "all", "limit": "100", "direction": "asc", "after": f"{day}T00:00:00Z"}
        orders = self._send("GET", "/v2/orders?" + urllib.parse.urlencode(query), None)
        trades = []
        for order in orders:
            quantity = float(order["filled_qty"] or 0)
            if not order["client_order_id"].startswith(f"cerebro-{day}-") or not quantity:
                continue
            price = float(order["filled_avg_price"])
            amount = round(quantity * price * (1 if order["side"] == "buy" else -1), 2)
            symbol = PARTS[order["symbol"]]
            trades.append(
                {"day": day.isoformat(), "symbol": symbol, "amount": amount, "price": price}
            )
        return trades

    def _find(self, name: str) -> Any:
        query = urllib.parse.urlencode({"client_order_id": name})
        try:
            return self._send("GET", f"/v2/orders:by_client_order_id?{query}", None)
        except BrokerError as exc:
            if exc.status == NOT_FOUND:
                return None
            raise


def refresh(state: engine.State, account: Account) -> None:
    """The broker says what there is. Dollars and Treasury bills are both cash here."""
    state.values = dict(account.values)
    state.values[CASH] += account.cash


def start(previous: date, account: Account) -> engine.State:
    return engine.new_state(previous, account.last_equity)


def operate(
    broker: Practice, state: engine.State, closes: engine.Closes, previous: date, day: date
) -> list[str]:
    """One session. Fails without touching ``state.last_day``, so the next try goes on."""
    if max(closes) != previous:
        raise engine.PriceError(f"faltan los precios del {previous}")
    engine.daily_growth(closes, sorted(closes)[-2], previous, state)  # refuses impossible prices
    account = broker.account()
    state.peak = max(state.peak, account.last_equity)
    events = []
    # The insurance looks at the account at the previous close, like the simulation.
    state.values = dict.fromkeys(state.values, 0.0) | {CASH: account.last_equity}
    if not state.braked and state.drawdown >= engine.BRAKE_DRAWDOWN:
        state.braked = True
        events.append(
            f"{day}: FRENO. La cuenta cayó {state.drawdown:.1%} desde su máximo. "
            "Vende todo y no compra hasta que lo rearmes."
        )
    month = date.fromisoformat(state.last_day)
    # Against the last day it traded, so a failed first day of the month isn't lost.
    new_month = (day.year, day.month) != (month.year, month.month)
    asked, targets = engine.decide(state, closes, previous, new_month, {})
    drawdown = round(state.drawdown, 4)

    refresh(state, account)
    changes = engine.wanted_changes(state, targets)
    problems = _execute(broker, account, state.equity, changes, targets, day)
    refresh(state, broker.account())
    trades = broker.filled(day)
    if trades:
        state.trades += trades
        events.append(f"{day}: {engine.describe(engine.holdings(state))}")
    events += problems
    state.asked = asked
    state.rebalance_next = state.rebalance_next and bool(problems)
    if not state.days or state.days[-1]["day"] != previous.isoformat():
        state.days.append(
            {"day": previous.isoformat(), "equity": account.last_equity, "drawdown": drawdown}
        )
    state.last_day = day.isoformat()
    return events


def _execute(
    broker: Practice,
    account: Account,
    equity: float,
    changes: dict[str, float],
    targets: dict[str, float],
    day: date,
) -> list[str]:
    """Sell, then buy with what there is, then leave the rest in Treasury bills."""
    problems: list[str] = []

    def go(symbol: str, amount: float, quantity: str | None = None) -> None:
        if abs(amount) < MIN_ORDER and not quantity:
            return
        try:
            order = broker.trade(day, symbol, amount, quantity)
        except BrokerError as exc:
            # 403 and 422 are Alpaca's answers to an order it won't take.
            if exc.status not in (403, 422):
                raise
            problems.append(
                f"{day}: Alpaca rechazó la orden de {BOUGHT_WITH.get(symbol, symbol)}: {exc}"
            )
            return
        if order["status"] != "filled":
            problems.append(
                f"{day}: la orden de {BOUGHT_WITH.get(symbol, symbol)} quedó en {order['status']}"
            )

    cushion = CUSHION * equity
    sales = {s: c for s, c in changes.items() if c < 0}
    buys = {s: c for s, c in changes.items() if c > 0}
    for symbol, change in sales.items():
        # By quantity when it leaves, or cents would stay behind.
        go(symbol, change, account.quantities.get(symbol) if targets[symbol] == 0 else None)
    if not buys and not sales and account.cash < engine.MIN_CHANGE * equity:
        return problems

    cash = broker.account().cash
    missing = sum(buys.values()) + cushion - cash
    if buys and missing > 0 and account.values[CASH] > 0:
        everything = missing >= account.values[CASH] * 0.99
        go(CASH, -missing, account.quantities[CASH] if everything else None)
        cash = broker.account().cash
    if buys:
        fits = min(1.0, max(0.0, cash - cushion) / sum(buys.values()))
        for symbol, change in buys.items():
            go(symbol, change * fits)
        cash = broker.account().cash
    spare = cash - cushion
    if spare > engine.MIN_CHANGE * equity:
        go(CASH, spare)
    return problems


def _moment(text: str) -> datetime:
    """Alpaca sends nanoseconds, which older versions of Python don't read."""
    return datetime.fromisoformat(re.sub(r"\.\d+", "", text).replace("Z", "+00:00"))
