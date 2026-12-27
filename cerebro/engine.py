"""Rules of the account. No clock, network or files, so a replay runs this same code.

One account follows several rules at once. Each has a fixed share of the money
(``SHARES``) and says how much of each part it wants; what is bought is the sum.

* ``reparto``, monthly: a part below its 200-day average gets half its weight.
* ``tendencia``, daily (Chan, Example 6.1): a part is wanted while it is above its
  price of 250 sessions ago, entering and leaving in 25 steps.

The insurance (Chan, chapter 8) looks at the whole account: everything shrinks as
it nears a 30% fall from its peak, and at 30% it stays in cash until a person
re-arms it.

Every decision uses the previous day's close and trades at the current close. It
never borrows or sells short.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

    from cerebro.companies import Part

WEIGHTS = {"SPY": 0.54, "IEF": 0.18, "GLD": 0.18, "BTC/USD": 0.10}
CRYPTO = "BTC/USD"
# How much risk to take, chosen by a person. The second one has twice the Bitcoin and
# the rest in the same proportions. The rules and the insurance are the same in both.
NORMAL, RISKY = "normal", "arriesgado"
LEVELS = {NORMAL: WEIGHTS, RISKY: {"SPY": 0.48, "IEF": 0.16, "GLD": 0.16, CRYPTO: 0.20}}
CASH = "BIL"  # Treasury bills of one to three months
STOCKS = "SPY"
# Of the money, for each rule. Equal and fixed, not chosen by which did better. An
# active strategy joins here, and in RULES, once it passes the backtest.
SHARES = {"reparto": 0.5, "tendencia": 0.5}
# Of the money, reserved for the trades of a model while it is on (``bets.py``).
TRADER_SHARE = 0.10
AVERAGE_DAYS = 200
DEFENSIVE_FACTOR = 0.5
LOOKBACK = 250
STEPS = 25
HISTORY_DAYS = LOOKBACK + STEPS
# What a plan based on the news may do to each part (see cerebro/noticias.py).
STANCES = {"menos": 0.5, "normal": 1.0, "mas": 1.25}
BRAKE_DRAWDOWN = 0.30
# Half of the Kelly leverage of these rules together, measured only with 2002-2012.
HALF_KELLY = 4.83
# Smaller differences, as a share of the account, aren't worth a trade.
MIN_CHANGE = 0.02
# Of each amount bought or sold. Crypto brokers charge more than stock ones.
COST = {"SPY": 0.0005, "IEF": 0.0005, "GLD": 0.0005, CRYPTO: 0.0025}
# More than this in a day is likely bad data. SPY fell 20% on its worst day and
# Bitcoin close to 40%.
MAX_DAILY_MOVE = {CRYPTO: 0.60}
MAX_DAILY_MOVE_DEFAULT = 0.25

Closes = dict[date, dict[str, float]]


class PriceError(Exception):
    """The prices can't be trusted, so nothing was changed."""


@dataclass
class State:
    last_day: str
    values: dict[str, float]
    peak: float
    benchmark: float  # the same money, all in stocks
    initial: float
    braked: bool = False
    # Set at the start and after re-arming: buy without waiting for a new month.
    rebalance_next: bool = True
    days: list[dict[str, Any]] = field(default_factory=list)
    trades: list[dict[str, Any]] = field(default_factory=list)
    # What each rule last asked for with all the money, and the stances applied on top.
    asked: dict[str, dict[str, float]] = field(default_factory=dict)
    stances: dict[str, str] = field(default_factory=dict)
    # The trades of a model and what is left of them. None if it was never turned on.
    trader: dict[str, Any] | None = None
    # Companies kept for years (``companies.py``). None if they were never turned on.
    companies: dict[str, Any] | None = None
    level: str = NORMAL
    # When it was changed and to which level, so the history can be read later.
    level_changes: list[dict[str, str]] = field(default_factory=list)
    # Money added later: what already entered and what enters at a coming close.
    deposits: list[dict[str, Any]] = field(default_factory=list)
    coming: list[dict[str, Any]] = field(default_factory=list)
    # How many times bigger the deposits made the account. Equity over units is what it
    # would be worth without them, so it only moves with what was won or lost.
    units: float = 1.0

    @property
    def equity(self) -> float:
        return sum(self.values.values()) + self.in_trades + self.in_companies

    @property
    def in_companies(self) -> float:
        return float(sum(c["value"] for c in self.companies["open"])) if self.companies else 0.0

    @property
    def in_trades(self) -> float:
        return float(sum(t["value"] for t in self.trader["open"])) if self.trader else 0.0

    @property
    def reserved(self) -> float:
        return TRADER_SHARE if self.trader and not self.trader["stopped"] else 0.0

    @property
    def put_in(self) -> float:
        return float(self.initial + sum(d["amount"] for d in self.deposits))

    @property
    def drawdown(self) -> float:
        return 1 - self.equity / self.peak

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> State:
        """Load a saved state. Parts added to the split since then start empty."""
        state = cls(**data)
        for symbol in WEIGHTS:
            if symbol not in state.values:
                state.values[symbol] = 0.0
                state.rebalance_next = True
        return state

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def new_state(last_day: date, amount: float) -> State:
    values = dict.fromkeys(WEIGHTS, 0.0) | {CASH: amount}
    return State(last_day.isoformat(), values, peak=amount, benchmark=amount, initial=amount)


def split_weights(closes: Closes, days: list[date], full: dict[str, float]) -> dict[str, float]:
    window = days[-AVERAGE_DAYS:]
    targets = {}
    for symbol, weight in full.items():
        average = sum(closes[d][symbol] for d in window) / AVERAGE_DAYS
        up = closes[days[-1]][symbol] > average
        targets[symbol] = weight if up else weight * DEFENSIVE_FACTOR
    return targets


def trend_weights(closes: Closes, days: list[date], full: dict[str, float]) -> dict[str, float]:
    pairs = list(zip(days[-HISTORY_DAYS:], days[-STEPS:], strict=False))
    targets = {}
    for symbol, weight in full.items():
        signals = sum(closes[now][symbol] > closes[then][symbol] for then, now in pairs)
        targets[symbol] = weight * signals / STEPS
    return targets


RULES = {"reparto": split_weights, "tendencia": trend_weights}
MONTHLY = {"reparto"}


def ask_rules(closes: Closes, day: date, level: str = NORMAL) -> dict[str, dict[str, float]]:
    """What each rule wants, looking only at closes up to ``day``."""
    days = [d for d in sorted(closes) if d <= day]
    if len(days) < HISTORY_DAYS:
        raise PriceError(f"hacen falta {HISTORY_DAYS} cierres hasta {day} y hay {len(days)}")
    return {name: rule(closes, days, LEVELS[level]) for name, rule in RULES.items()}


def combine(asked: dict[str, dict[str, float]]) -> dict[str, float]:
    return {s: sum(SHARES[name] * asked[name][s] for name in SHARES) for s in WEIGHTS}


def target_weights(closes: Closes, day: date) -> dict[str, float]:
    """Weight of each part in the whole account, before the insurance."""
    return combine(ask_rules(closes, day))


def insurance(drawdown: float) -> float:
    """Share of the targets to hold: 1 until a fall of about 12%, 0 at the limit."""
    cushion = max(0.0, BRAKE_DRAWDOWN - drawdown) / (1 - drawdown)
    return min(1.0, HALF_KELLY * cushion)


def tilt(rule: dict[str, float], stances: dict[str, str]) -> dict[str, float]:
    """Apply a plan to the weights the rules ask for. It never adds up to more than the account."""
    tilted = {s: w * STANCES[stances.get(s, "normal")] for s, w in rule.items()}
    return {s: w / max(1.0, sum(tilted.values())) for s, w in tilted.items()}


def advance(
    state: State,
    closes: Closes,
    stances_on: Callable[[date], dict[str, str]] | None = None,
    trades: Callable[[State, date, date], list[str]] | None = None,
    companies: Part | None = None,
) -> list[str]:
    """Process every day after ``state.last_day``. Returns what a person should know.

    ``stances_on`` gives the plan known before the close of a day, if there is one.
    ``trades`` moves the trades of a model from one day to the next, and ``companies``
    the ones kept for years, which take their money from the part in shares.

    The state is only touched once each day's prices were checked.
    """
    days = sorted(closes)
    previous = date.fromisoformat(state.last_day)
    if previous not in closes:
        raise PriceError(f"faltan los precios del {previous}, el último día procesado")
    events: list[str] = []
    for day in days[days.index(previous) + 1 :]:
        growth = daily_growth(closes, previous, day, state)
        new_month = (day.year, day.month) != (previous.year, previous.month)
        stances = stances_on(day) if stances_on else {}
        asked, targets = decide(state, closes, previous, new_month, stances)
        if trades:
            events += trades(state, previous, day)
        if companies:
            events += companies.grow(state, previous, day)
        for symbol, change in growth.items():
            state.values[symbol] *= change
        state.benchmark *= growth[STOCKS]
        state.peak = max(state.peak, state.equity)
        events += add_money(state, day)
        state.asked, state.stances = asked, stances
        room = targets[STOCKS]
        if companies:
            targets[STOCKS] = room - companies.planned(state, room)
        traded = _trade(state, targets, day)
        chosen = companies.trade(state, room, day) if companies else []
        if traded:
            others = (state.in_companies + state.in_trades) / state.equity
            events.append(f"{day}: {describe(holdings(state), others)}")
        events += chosen
        state.rebalance_next = False
        if not state.braked and state.drawdown >= BRAKE_DRAWDOWN:
            state.braked = True
            events.append(
                f"{day}: FRENO. La cuenta cayó {state.drawdown:.1%} desde su máximo. "
                "Al próximo cierre vende lo que quede y no compra hasta que lo rearmes."
            )
        close_day(state, day)
        previous = day
    return events


def add_money(state: State, day: date) -> list[str]:
    """Let in the deposits written before ``day``, at its close.

    The peak grows in the same proportion, so the fall stays the same: new money doesn't
    hide a loss from the insurance. The benchmark gets the same money at the same close.
    """
    due = [d for d in state.coming if d["day"] < day.isoformat()]
    if not due:
        return []
    state.coming = [d for d in state.coming if d not in due]
    amount = sum(d["amount"] for d in due)
    equity = state.equity
    bigger = 1 + amount / equity
    state.values[CASH] += amount
    state.benchmark += amount
    state.peak *= bigger
    # Each one buys its part of the account at today's value, like in a fund.
    bought = state.units / equity
    state.units *= bigger
    state.deposits += [d | {"entered": day.isoformat(), "units": d["amount"] * bought} for d in due]
    state.rebalance_next = True  # small amounts would stay in cash
    return [f"{day}: entró un aporte de USD {amount:,.2f}"]


def parts(state: State) -> dict[str, tuple[float, float]]:
    """What each one put in and what their part is worth today. The start is one unit."""
    each = {"inicio": (state.initial, 1.0)}
    for d in state.deposits:
        amount, units = each.get(d["who"], (0.0, 0.0))
        each[d["who"]] = (amount + d["amount"], units + d["units"])
    return {who: (a, u / state.units * state.equity) for who, (a, u) in each.items()}


def decide(
    state: State, closes: Closes, previous: date, new_month: bool, stances: dict[str, str]
) -> tuple[dict[str, dict[str, float]], dict[str, float]]:
    """What each rule asks for with the closes up to ``previous``, and the weights to hold."""
    asked = ask_rules(closes, previous, state.level)
    if not (new_month or state.rebalance_next):
        asked |= {name: state.asked[name] for name in MONTHLY if name in state.asked}
    share = 0.0 if state.braked else insurance(state.drawdown) * (1 - state.reserved)
    return asked, {s: w * share for s, w in tilt(combine(asked), stances).items()}


def daily_growth(closes: Closes, previous: date, day: date, state: State) -> dict[str, float]:
    """How much each part was multiplied by, refusing jumps that look like bad data."""
    growth = {s: closes[day][s] / closes[previous][s] for s in state.values}
    for symbol, change in growth.items():
        if abs(change - 1) > MAX_DAILY_MOVE.get(symbol, MAX_DAILY_MOVE_DEFAULT):
            raise PriceError(
                f"{symbol} se movió {change - 1:+.0%} el {day}: puede ser un precio mal cargado"
            )
    return growth


def close_day(state: State, day: date) -> None:
    state.days.append(
        {
            "day": day.isoformat(),
            "equity": round(state.equity, 2),
            "drawdown": round(state.drawdown, 4),
            "benchmark": round(state.benchmark, 2),
            "units": state.units,
        }
    )
    state.last_day = day.isoformat()


def rearm(state: State) -> None:
    """Invest again at the next close. The limit counts from today's money, not the old peak."""
    state.braked = False
    state.peak = state.equity
    state.rebalance_next = True


def set_level(state: State, level: str) -> None:
    """Follow another level from the next close on. The money and the history stay."""
    if level == state.level:
        return
    state.level = level
    state.level_changes.append({"day": state.last_day, "level": level})
    state.rebalance_next = True


def holdings(state: State) -> dict[str, float]:
    return {s: state.values[s] / state.equity for s in WEIGHTS}


def describe(targets: dict[str, float], others: float = 0.0) -> str:
    """``others`` is what is in companies and in trades, which aren't one of the parts."""
    names = {"SPY": "acciones", "IEF": "bonos", "GLD": "oro", CRYPTO: "Bitcoin"}
    parts = [f"{percent(targets[s])} {names[s]}" for s in WEIGHTS]
    if round(others, 3):
        parts.append(f"{percent(others)} empresas y trades")
    return ", ".join(parts) + f" y {percent(1 - sum(targets.values()) - others)} efectivo"


def percent(share: float) -> str:
    """27%, but 4,5% when the decimal matters."""
    return f"{share * 100:.1f}".removesuffix(".0").replace(".", ",") + "%"


def wanted_changes(state: State, targets: dict[str, float]) -> dict[str, float]:
    """Dollars to buy (or sell, if negative) of each part. Small differences are left alone."""
    equity = state.equity
    changes = {}
    for symbol, weight in targets.items():
        change = equity * weight - state.values[symbol]
        closing = weight == 0 and state.values[symbol] > 0
        if closing or abs(change) > MIN_CHANGE * equity or (state.rebalance_next and change):
            changes[symbol] = change
    return changes


def _trade(state: State, targets: dict[str, float], day: date) -> bool:
    changes = wanted_changes(state, targets)
    # Sell first. Parts left alone can have grown past their weight, so what is
    # wanted may cost more than the cash there is: then buy less of everything.
    for symbol, change in changes.items():
        if change < 0:
            state.values[symbol] += change
            state.values[CASH] -= change * (1 - COST[symbol])
    bill = sum(c * (1 + COST[s]) for s, c in changes.items() if c > 0)
    fits = min(1.0, state.values[CASH] / bill) if bill else 1.0
    for symbol in [s for s, c in changes.items() if c > 0]:
        changes[symbol] *= fits
        state.values[symbol] += changes[symbol]
        state.values[CASH] -= changes[symbol] * (1 + COST[symbol])
    state.values[CASH] = max(0.0, state.values[CASH])  # rounding
    done = [(s, round(c, 2)) for s, c in changes.items() if abs(c) >= 0.01]
    state.trades += [{"day": day.isoformat(), "symbol": s, "amount": c} for s, c in done]
    return bool(done)
