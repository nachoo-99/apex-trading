"""Rules of the split. No clock, network or files, so a replay runs this same code.

* Monthly: each part whose price is below its 200-day average gets half its
  weight, the rest goes to cash.
* Daily: if the account falls 25% from its peak, everything goes to cash until
  a person re-arms it.

Every decision uses the previous day's close and trades at the current close.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

NAME = "Cerebro"
WEIGHTS = {"SPY": 0.54, "IEF": 0.18, "GLD": 0.18, "BTC/USD": 0.10}
CRYPTO = "BTC/USD"
CASH = "BIL"  # Treasury bills of one to three months
STOCKS = "SPY"
AVERAGE_DAYS = 200
DEFENSIVE_FACTOR = 0.5
# What a plan based on the news may do to each part (see cerebro/noticias.py).
STANCES = {"menos": 0.5, "normal": 1.0, "mas": 1.25}
BRAKE_DRAWDOWN = 0.25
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
    # What the monthly rule last asked for, and the stances applied on top of it.
    rule: dict[str, float] = field(default_factory=dict)
    stances: dict[str, str] = field(default_factory=dict)

    @property
    def equity(self) -> float:
        return sum(self.values.values())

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


def target_weights(closes: Closes, day: date) -> dict[str, float]:
    """Weight of each part, looking only at closes up to ``day``."""
    window = [d for d in sorted(closes) if d <= day][-AVERAGE_DAYS:]
    if len(window) < AVERAGE_DAYS:
        raise PriceError(f"hacen falta {AVERAGE_DAYS} cierres hasta {day} y hay {len(window)}")
    targets = {}
    for symbol, weight in WEIGHTS.items():
        average = sum(closes[d][symbol] for d in window) / AVERAGE_DAYS
        up = closes[day][symbol] > average
        targets[symbol] = weight if up else weight * DEFENSIVE_FACTOR
    return targets


def tilt(rule: dict[str, float], stances: dict[str, str]) -> dict[str, float]:
    """Apply a plan to the rule's weights. It never adds up to more than the account."""
    tilted = {s: w * STANCES[stances.get(s, "normal")] for s, w in rule.items()}
    return {s: w / max(1.0, sum(tilted.values())) for s, w in tilted.items()}


def advance(
    state: State, closes: Closes, stances_on: Callable[[date], dict[str, str]] | None = None
) -> list[str]:
    """Process every day after ``state.last_day``. Returns what a person should know.

    ``stances_on`` gives the plan known before the close of a day, if there is one.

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
        targets: dict[str, float] | None = None
        stances = stances_on(day) if stances_on else {}
        if state.braked:
            if any(state.values[s] for s in WEIGHTS):
                targets = dict.fromkeys(WEIGHTS, 0.0)
        elif new_month or state.rebalance_next:
            state.rule = target_weights(closes, previous)
            targets = tilt(state.rule, stances)
        elif stances != state.stances:
            targets = tilt(state.rule, stances)

        for symbol, change in growth.items():
            state.values[symbol] *= change
        state.benchmark *= growth[STOCKS]
        state.peak = max(state.peak, state.equity)
        if targets is not None:
            _trade(state, targets, day)
            state.stances = stances
            state.rebalance_next = False
            events.append(f"{day}: {describe(targets)}")
        if not state.braked and state.drawdown >= BRAKE_DRAWDOWN:
            state.braked = True
            events.append(
                f"{day}: FRENO. La cuenta cayó {state.drawdown:.1%} desde su máximo. "
                "Al próximo cierre vende todo y no compra hasta que lo rearmes."
            )
        close_day(state, day)
        previous = day
    return events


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
        }
    )
    state.last_day = day.isoformat()


def rearm(state: State) -> None:
    """Invest again at the next close. The 25% counts from today's money, not the old peak."""
    state.braked = False
    state.peak = state.equity
    state.rebalance_next = True


def describe(targets: dict[str, float]) -> str:
    names = {"SPY": "acciones", "IEF": "bonos", "GLD": "oro", CRYPTO: "Bitcoin"}
    parts = [f"{percent(targets[s])} {names[s]}" for s in WEIGHTS]
    return ", ".join(parts) + f" y {percent(1 - sum(targets.values()))} efectivo"


def percent(share: float) -> str:
    """27%, but 4,5% when the decimal matters."""
    return f"{share * 100:.1f}".removesuffix(".0").replace(".", ",") + "%"


def _trade(state: State, targets: dict[str, float], day: date) -> None:
    equity = state.equity
    changes = {s: equity * w - state.values[s] for s, w in targets.items()}
    equity -= sum(COST[s] * abs(c) for s, c in changes.items())
    for symbol, change in changes.items():
        if abs(change) >= 0.01:
            state.trades.append(
                {"day": day.isoformat(), "symbol": symbol, "amount": round(change, 2)}
            )
    state.values = {s: equity * w for s, w in targets.items()}
    state.values[CASH] = equity * (1 - sum(targets.values()))
