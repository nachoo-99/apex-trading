"""Does the model choose better than its own manual? Only written down: it trades nothing.

Next to each closed trade goes what a fixed rule did with every signal the strategies gave
that same night. It comes from prices, so it costs nothing, and the model never reads it.
"""

from __future__ import annotations

import statistics
from datetime import date, datetime, timedelta
from itertools import pairwise
from typing import TYPE_CHECKING, Any

from cerebro import bets, playbook, trader
from cerebro.prices import daily_bars

if TYPE_CHECKING:
    from collections.abc import Callable

    from cerebro.engine import State

    Days = dict[date, dict[str, float]]

# What the model chooses freely, fixed: the first stop, in daily ranges.
TREND_STOP, TARGET_STOP = 3, 2


def compare(state: State, now: datetime, fetch: Callable[[str], dict[str, Any]]) -> None:
    """Next to each closed trade, what the rule did with the signals of the same day.

    It comes from prices and is worked out again every night until all of them ended, so
    there is nothing else to keep in the account.
    """
    part = state.trader
    pending = [t for t in bets.of_this_version(part) if "rule" not in t] if part else []
    if part is None or not pending:
        return
    first = date.fromisoformat(min(t["day"] for t in pending))
    names = [*trader.UNIVERSE, *trader.REFERENCES]
    bars = daily_bars(names, first - trader.HISTORY - timedelta(days=7), now, fetch)
    last = date.fromisoformat(state.last_day)
    bars = {s: {d: b for d, b in days.items() if d <= last} for s, days in bars.items()}
    for trade in pending:
        rule = by_rule(part, trade, bars)
        if rule is not None:
            trade["rule"] = rule


def by_rule(
    part: dict[str, Any], trade: dict[str, Any], bars: dict[str, Days]
) -> dict[str, Any] | None:
    """How the signals of that day did against the list. None while one is still open."""
    started = date.fromisoformat(trade["day"])
    decided = max(d for d in bars[playbook.STOCKS] if d < started)
    whole = until(bars, decided)
    found = playbook.measures(whole, [s for s in whole if s in trader.UNIVERSE])
    market = playbook.market(found)
    day = decided.isoformat()
    # As it was that night: what it already had and what was paused were not options.
    before = [t for t in part["closed"] if t["closed"] <= day]
    others = [t for t in part["closed"] + part["open"] if t["day"] <= day]
    taken = {t["symbol"] for t in others if t.get("closed", "9") > day}
    resting = playbook.paused({"closed": before})
    plain = {
        s: {d: (b["o"], b["h"], b["l"], b["c"]) for d, b in days.items()}
        for s, days in bars.items()
        if s in trader.UNIVERSE
    }
    extras = []
    for name, strategy in playbook.STRATEGIES.items():
        if market not in strategy.markets or name in resting:
            continue
        for symbol in plain:
            if symbol in taken or symbol not in whole or not strategy.fits(found[symbol]):
                continue
            signal = fixed_exit(name, found[symbol], whole[symbol][decided]["c"])
            ended, extra = follow(signal, symbol, plain, decided)
            if not ended:
                return None
            if extra is not None:
                extras.append(extra)
    return {"count": len(extras), "extra": statistics.fmean(extras) if extras else None}


def fixed_exit(name: str, measured: dict[str, Any], price: float) -> dict[str, Any]:
    """The plan of a signal when nobody chooses."""
    strategy = playbook.STRATEGIES[name]
    ranges = TREND_STOP if strategy.trend else TARGET_STOP
    low, high = bets.STOP_RANGE
    risk = min(high, max(low, ranges * measured["range"]))
    order = {"strategy": name, "last": price, "stop": price * (1 - risk)}
    order |= playbook.exits(order, measured)
    if strategy.sessions:
        order["target"] = price * (1 + strategy.reward * risk)
        order["max_sessions"] = strategy.sessions[1]
    return order


def follow(
    signal: dict[str, Any], symbol: str, bars: bets.Bars, decided: date
) -> tuple[bool, float | None]:
    """Whether it ended, and what it made over the list if it ever started."""
    days = sorted({d for prices in bars.values() for d in prices if d >= decided})
    if len(days) < 2:
        return False, None
    prices, start = bars[symbol], days[1]
    if start not in prices or bets.problem(signal, prices[start][0]):
        return True, None
    entry = prices[start][0]
    trade = signal | {"first_stop": signal["stop"], "top": entry, "sessions": 0}
    whole_list = statistics.fmean(p[start][3] / p[start][0] for p in bars.values() if start in p)
    for previous, day in pairwise(days):
        if day not in prices:
            continue  # halted
        trade["sessions"] += 1
        if day > start:
            whole_list *= bets.average_growth(bars, previous, day)
        exit_ = bets.leave(trade, prices[day], None)
        if exit_:
            price, _, cost = exit_
            return True, price / entry * (1 - bets.COST) * (1 - cost) - whole_list
    # One that stopped trading would keep the others waiting forever.
    return len(days) > 2 * playbook.TREND_SESSIONS, None


def until(bars: dict[str, Days], day: date) -> dict[str, Days]:
    """The prices as they were seen on ``day``, of what has enough of them."""
    since = day - trader.HISTORY
    cut = {s: {d: b for d, b in days.items() if since <= d <= day} for s, days in bars.items()}
    return {s: days for s, days in cut.items() if trader.complete(days, day)}


def summary(part: dict[str, Any]) -> str:
    better = [
        t["gain"] - t["list"] - t["rule"]["extra"]
        for t in bets.of_this_version(part)[: bets.ENOUGH]
        if t.get("rule") and t["rule"]["count"]
    ]
    if not better:
        return ""
    return (
        f"\n  Contra seguir el manual sin IA: {statistics.fmean(better):+.1%} por trade en "
        f"{len(better)} (t = {bets.t_statistic(better):.1f}). Solo se anota y se mira a los "
        f"{bets.ENOUGH}."
    )
