"""The part of the account that a model trades. No clock, network or files.

A model proposes (``trader.py``) and everything that touches money happens here, with
fixed limits. Each trade is written before it starts: why, the most it can lose, how
it leaves when it wins and how long it may last. Nobody changes it later.

It wins in one of two ways: at a fixed target, or, for a trend, with an exit that
follows the highest close from a fixed distance and never goes down.

It lives inside the account of ``engine.py``: same money, same insurance.
"""

from __future__ import annotations

import math
import statistics
from typing import TYPE_CHECKING, Any

from cerebro.engine import CASH, TRADER_SHARE, PriceError, State, insurance

if TYPE_CHECKING:
    from datetime import date

# Day, then open, high, low and close.
Bar = tuple[float, float, float, float]
Bars = dict[str, dict["date", Bar]]

MAX_OPEN = 4
SIZE = TRADER_SHARE / MAX_OPEN  # of the account, for each trade
NEW_PER_DAY = 2
STOP_RANGE = (0.02, 0.12)  # distance from the price to the losing exit
COST = 0.001  # each side: Alpaca charges no commission, this is the spread
STOP_COST = 0.002  # a stop sells in a hurry
MAX_LOSS = 0.02  # of the account when it started: past it, the model is turned off
MIN_VALUE = 10.0
MAX_DAILY_MOVE = 0.60
# Of the list, the instructions, the strategies and the model. Raise it when any of
# them changes: only the trades of this version count for the verdict.
VERSION = 2
ENOUGH = 100  # closed trades to judge it, once
NEEDED_T = 2.0


def new_trader(state: State) -> dict[str, Any]:
    return {
        "since": state.last_day,
        "initial": state.equity / state.units,
        "orders": [],
        "open": [],
        "closed": [],
        "notes": [],
        "spent": {},
        "decided": None,
        "stopped": None,
    }


def problem(trade: dict[str, Any], price: float) -> str | None:
    """Why a trade can't start at this price, if it can't."""
    loss = 1 - trade["stop"] / price
    if not STOP_RANGE[0] <= loss <= STOP_RANGE[1]:
        return f"la salida con pérdida queda a {loss:.1%} del precio"
    if trade["target"] is not None and trade["target"] / price - 1 < loss:
        return "arriesga más de lo que busca ganar"
    return None


def session(state: State, previous: date, day: date, bars: Bars) -> list[str]:
    """What happened to the trades on ``day``, knowing only orders written before it."""
    trader = state.trader
    if trader is None:
        return []
    live = trader["open"] + trader["orders"]
    for trade in live:
        _check(trade, bars.get(trade["symbol"], {}), previous, day)
    for trade in live:
        _rescale(trade, bars.get(trade["symbol"], {}).get(previous))

    events: list[str] = []
    leaving = "freno de la cuenta" if state.braked else trader["stopped"]
    average = average_growth(bars, previous, day)
    for trade in list(trader["open"]):
        bar = bars.get(trade["symbol"], {}).get(day)
        if bar is None:
            continue  # halted: it keeps its last value
        trade["sessions"] += 1
        trade["list"] *= average
        events += _follow(state, trade, bar, day, leaving)

    orders, trader["orders"] = trader["orders"], []
    for order in orders:
        if day.isoformat() < order["from"]:
            trader["orders"].append(order)
            continue
        bar = bars.get(order["symbol"], {}).get(day)
        if leaving or bar is None or len(trader["open"]) >= MAX_OPEN:
            continue
        reason = problem(order, bar[0])
        if reason:
            events.append(f"{day}: no compró {order['symbol']} a la apertura: {reason}")
            continue
        order["list"] = statistics.fmean(p[day][3] / p[day][0] for p in bars.values() if day in p)
        events += _open(state, order, bar, day)

    if trader["stopped"] is None and own_result(trader) <= -MAX_LOSS * trader["initial"]:
        trader["stopped"] = f"perdió {MAX_LOSS:.0%} de la cuenta"
        events.append(f"{day}: la IA {trader['stopped']} y se apaga. Mañana cierra lo que tenga.")
    return events


def result(trader: dict[str, Any]) -> float:
    """Dollars won or lost so far, after costs and before paying for the model."""
    still = sum(t["value"] - t["paid"] for t in trader["open"])
    return float(sum(t["dollars"] for t in trader["closed"]) + still)


def own_result(trader: dict[str, Any]) -> float:
    """The same, as if nobody had ever added money: deposits make later trades bigger."""
    still = sum((t["value"] - t["paid"]) / t.get("units", 1.0) for t in trader["open"])
    return float(sum(own_dollars(t) for t in trader["closed"]) + still)


def own_dollars(trade: dict[str, Any]) -> float:
    return float(trade["dollars"] / (trade.get("units") or 1.0))


def of_this_version(trader: dict[str, Any]) -> list[dict[str, Any]]:
    return [t for t in trader["closed"] if t.get("rules") == VERSION]


def t_statistic(values: list[float]) -> float:
    """How far the average is from zero, measured in its own noise."""
    if len(values) < 2 or not (spread := statistics.stdev(values)):
        return 0.0
    return statistics.fmean(values) / spread * math.sqrt(len(values))


def verdict(trader: dict[str, Any]) -> str:
    """The rule written before the first trade. It looks once, at the first ``ENOUGH``."""
    closed = of_this_version(trader)
    if len(closed) < ENOUGH:
        return f"Van {len(closed)} de {ENOUGH} trades cerrados: todavía no se puede juzgar."
    first = closed[:ENOUGH]
    extra = [t["gain"] - t["list"] for t in first]
    t = t_statistic(extra)
    dollars = sum(own_dollars(t) for t in first) - first[-1]["spent"]
    passed = t >= NEEDED_T and dollars > 0
    return (
        f"{'SIRVE' if passed else 'NO SIRVE'}: en los primeros {ENOUGH} trades, "
        f"{statistics.fmean(extra):+.2%} por trade contra la lista (t = {t:.1f}, hace falta "
        f"{NEEDED_T:.0f}) y USD {dollars:+,.2f} después de pagar el modelo."
    )


def _check(trade: dict[str, Any], prices: dict[date, Bar], previous: date, day: date) -> None:
    before, now = prices.get(previous), prices.get(day)
    if before and now and abs(now[3] / before[3] - 1) > MAX_DAILY_MOVE:
        raise PriceError(f"{trade['symbol']} se movió {now[3] / before[3] - 1:+.0%} el {day}")


def _rescale(trade: dict[str, Any], before: Bar | None) -> None:
    """Splits and dividends change every past price, so the written ones follow."""
    if before is None:
        return
    factor = before[3] / trade["last"]
    for name in ("stop", "first_stop", "target", "last", "entry", "top"):
        if trade.get(name) is not None:
            trade[name] *= factor


def average_growth(bars: Bars, previous: date, day: date) -> float:
    growth = [p[day][3] / p[previous][3] for p in bars.values() if day in p and previous in p]
    return statistics.fmean(growth) if growth else 1.0


def _open(state: State, order: dict[str, Any], bar: Bar, day: date) -> list[str]:
    assert state.trader is not None
    wanted = SIZE * state.equity * insurance(state.drawdown)
    paid = min(wanted, state.values[CASH])
    if paid < MIN_VALUE:
        return []
    state.values[CASH] -= paid
    price = bar[0]
    # ``paid`` includes the cost, so a trade that goes nowhere shows a loss.
    trade = order | {
        "day": day.isoformat(),
        "entry": price,
        "last": price,
        "top": price,
        "first_stop": order["stop"],
        "paid": paid,
        "units": state.units,
        "value": paid * (1 - COST),
        "sessions": 1,
    }
    state.trader["open"].append(trade)
    text = (
        f"{day}: la IA compró {trade['symbol']} por USD {paid:,.2f} a {price:,.2f}. "
        f"{exit_plan(trade)} Motivo: {trade['reason']}"
    )
    return [text, *_follow(state, trade, bar, day, None)]


def exit_plan(trade: dict[str, Any]) -> str:
    """How it leaves, for a person."""
    if trade.get("trail"):
        wins = f"Si sube, la salida sube detrás, a {trade['trail']:.1%} del cierre más alto"
    else:
        wins = f"Si gana, sale en {trade['target']:,.2f}"
    return (
        f"Sale en {trade['stop']:,.2f} si baja. {wins}. "
        f"Dura {trade['max_sessions']} ruedas como máximo."
    )


def leave(trade: dict[str, Any], bar: Bar, leaving: str | None) -> tuple[float, str, float] | None:
    """Price, reason and cost of the exit, if it has to. Otherwise the exit follows the close.

    If a day touched both exits, it counts as the losing one.
    """
    opened, high, low, close = bar
    if leaving:
        return opened, leaving, COST
    if low <= trade["stop"]:
        raised = trade["stop"] > trade.get("first_stop", trade["stop"])
        why = "bajó hasta la salida, que había subido" if raised else "llegó a la pérdida máxima"
        return min(opened, trade["stop"]), why, STOP_COST
    if trade["target"] is not None and high >= trade["target"]:
        return max(opened, trade["target"]), "llegó al objetivo", COST
    if trade["sessions"] >= trade["max_sessions"]:
        return close, "se cumplió el plazo", COST
    if trade.get("trail"):
        # With the close, so it counts from the next session on.
        trade["top"] = max(trade["top"], close)
        trade["stop"] = max(trade["stop"], trade["top"] * (1 - trade["trail"]))
    return None


def _follow(
    state: State, trade: dict[str, Any], bar: Bar, day: date, leaving: str | None
) -> list[str]:
    exit_ = leave(trade, bar, leaving)
    if exit_ is None:
        trade["value"] *= bar[3] / trade["last"]
        trade["last"] = bar[3]
        return []
    price, why, cost = exit_
    assert state.trader is not None
    got = trade["value"] * price / trade["last"] * (1 - cost)
    state.values[CASH] += got
    state.trader["open"].remove(trade)
    dollars, gain = got - trade["paid"], got / trade["paid"] - 1
    kept = (
        "symbol", "strategy", "market", "reason", "wrong_if", "rules",
        "day", "entry", "first_stop", "stop", "target", "trail", "paid", "sessions", "units",
    )  # fmt: skip
    state.trader["closed"].append(
        {name: trade.get(name) for name in kept}
        | {
            "closed": day.isoformat(),
            "price": price,
            "why": why,
            "dollars": dollars,
            "gain": gain,
            "list": trade["list"] - 1,
            "spent": sum(state.trader["spent"].values()),
        }
    )
    return [f"{day}: la IA vendió {trade['symbol']} ({why}): USD {dollars:+,.2f}, {gain:+.1%}"]
