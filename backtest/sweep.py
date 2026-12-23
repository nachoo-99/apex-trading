"""Thousands of rules at once, on vectorbt, to look for one worth writing in the bot.

This is the wide end of the funnel. vectorbt trades every combination of rule,
parameters and market in minutes, and a rule is a few lines of array code. What
survives still has to be written as a strategy of the bot and pass its own
replay, which runs the code that trades.

Two things keep a search this wide honest. The best of thousands is judged
against the best that luck alone would produce (:func:`best_by_luck`), and the
last years are never loaded while searching: only the finalists see them, once.

Decisions are taken at a close and traded at the next open.
"""

from __future__ import annotations

import gc
from dataclasses import dataclass
from itertools import product
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from backtest.daily import Panel

Array = np.ndarray
BORROW = 0.005  # yearly fee on shorts


@dataclass(slots=True, frozen=True)
class Config:
    rule: str
    params: tuple[float, ...]
    trend_filter: bool  # buy only above the 200-day average, short only below
    short: bool

    @property
    def is_ranking(self) -> bool:
        return self.rule in RANKINGS

    def __str__(self) -> str:
        extras = [text for text, on in (("filtro", self.trend_filter), ("corto", self.short)) if on]
        numbers = ", ".join(f"{p:g}" for p in self.params)
        return " ".join([f"{self.rule}({numbers})", *extras])


@dataclass(slots=True)
class Signals:
    """Conditions at each close, one column per symbol."""

    buy: Array
    sell: Array
    short: Array
    cover: Array


# ── Rules for each symbol on its own ─────────────────────────────────


class _Indicators:
    """The averages many rules share, computed once per market."""

    def __init__(self, panel: Panel) -> None:
        self.panel = panel
        self.close = pd.DataFrame(panel.close)
        self._cache: dict[tuple[str, float], Array] = {}

    def _keep(self, name: str, days: float, make: Callable[[], pd.DataFrame]) -> Array:
        key = (name, days)
        if key not in self._cache:
            self._cache[key] = make().to_numpy()
        return self._cache[key]

    def mean(self, days: float) -> Array:
        return self._keep("mean", days, lambda: self.close.rolling(int(days)).mean())

    def std(self, days: float) -> Array:
        return self._keep("std", days, lambda: self.close.rolling(int(days)).std())

    def high(self, days: float) -> Array:
        return self._keep("high", days, lambda: self.close.rolling(int(days)).max())

    def low(self, days: float) -> Array:
        return self._keep("low", days, lambda: self.close.rolling(int(days)).min())

    def ema(self, days: float) -> Array:
        return self._keep(
            "ema",
            days,
            lambda: self.close.ewm(span=days, adjust=False, min_periods=int(days)).mean(),
        )

    def change(self, days: float) -> Array:
        return self._keep("change", days, lambda: self.close.pct_change(int(days)))

    def volatility(self, days: float) -> Array:
        return self._keep(
            "volatility", days, lambda: self.close.pct_change().rolling(int(days)).std()
        )

    def rsi(self, days: float) -> Array:
        def make() -> pd.DataFrame:
            move = self.close.diff()
            up = move.clip(lower=0).ewm(alpha=1 / days, min_periods=int(days)).mean()
            down = (-move).clip(lower=0).ewm(alpha=1 / days, min_periods=int(days)).mean()
            return 100 * up / (up + down)

        return self._keep("rsi", days, make)


def _state(up: Array, down: Array) -> Signals:
    """In while one side holds, and turned around when the other does."""
    return Signals(up, ~up, down, ~down)


def _crossing(i: _Indicators, fast: float, slow: float) -> Signals:
    return _state(i.mean(fast) > i.mean(slow), i.mean(fast) < i.mean(slow))


def _channel(i: _Indicators, enter: float, leave: float) -> Signals:
    x = i.panel.close
    return Signals(x >= i.high(enter), x <= i.low(leave), x <= i.low(enter), x >= i.high(leave))


def _momentum(i: _Indicators, days: float, skip: float) -> Signals:
    past = _past_change(i, days, skip)
    return _state(past > 0, past < 0)


def _past_change(i: _Indicators, days: float, skip: float) -> Array:
    if not skip:
        return i.change(days)
    return (1 + i.change(days)) / (1 + i.change(skip)) - 1


def _rsi(i: _Indicators, days: float, low: float, leave: float) -> Signals:
    r = i.rsi(days)
    return Signals(r < low, r > leave, r > 100 - low, r < 100 - leave)


def _bands(i: _Indicators, days: float, width: float) -> Signals:
    x, mean, edge = i.panel.close, i.mean(days), width * i.std(days)
    return Signals(x < mean - edge, x >= mean, x > mean + edge, x <= mean)


def _breakout(i: _Indicators, days: float, width: float) -> Signals:
    x, mean, edge = i.panel.close, i.mean(days), width * i.std(days)
    return Signals(x > mean + edge, x <= mean, x < mean - edge, x >= mean)


def _macd(i: _Indicators, fast: float, slow: float, signal: float) -> Signals:
    line = pd.DataFrame(i.ema(fast) - i.ema(slow))
    gap = (line - line.ewm(span=signal, adjust=False, min_periods=int(signal)).mean()).to_numpy()
    return _state(gap > 0, gap < 0)


def _streak(i: _Indicators, days: float, average: float) -> Signals:
    """After several days in a row, until a day the other way or the average."""
    move = pd.DataFrame(np.sign(i.close.diff().to_numpy()))
    run = move.rolling(int(days)).sum().to_numpy()
    if average:
        up, down = i.panel.close > i.mean(average), i.panel.close < i.mean(average)
    else:
        up, down = move.to_numpy() > 0, move.to_numpy() < 0
    return Signals(run == -days, up, run == days, down)


def _bar_position(i: _Indicators, low: float, leave: float) -> Signals:
    """Where the day closed between its low and its high."""
    p = i.panel
    spread = p.high - p.low
    where = np.divide(p.close - p.low, spread, out=np.full_like(spread, 0.5), where=spread > 0)
    return Signals(where < low, where > leave, where > 1 - low, where < 1 - leave)


def _month_turn(i: _Indicators, last: float, first: float) -> Signals:
    """The last and first trading days of each month, which the calendar tells ahead."""
    days = i.panel.days
    # Weekdays stand for trading days: the real ones ahead aren't known for sure.
    month = days.astype("datetime64[M]")
    since = np.busday_count(month.astype("datetime64[D]"), days) + 1
    until = np.busday_count(days, (month + np.timedelta64(1, "M")).astype("datetime64[D]"))
    # Decided the evening before, so it looks one day ahead.
    inside = (until <= last + 1) | (since < first)
    up = np.repeat(inside[:, None], i.panel.close.shape[1], axis=1)
    return Signals(up, ~up, np.zeros_like(up), ~np.zeros_like(up))


RULES: dict[str, tuple[Callable[..., Signals], list[tuple[float, ...]]]] = {
    "cruce de medias": (
        _crossing,
        [(f, s) for f, s in product((5, 10, 20, 50), (20, 50, 100, 200)) if f < s],
    ),
    "canal": (
        _channel,
        [(n, m) for n, m in product((20, 50, 100, 200), (10, 20, 50)) if m < n],
    ),
    "impulso": (_momentum, list(product((40, 60, 120, 250), (0, 20)))),
    "rsi": (_rsi, list(product((2, 3, 5, 14), (5, 10, 20, 30), (50, 70)))),
    "bandas, vuelta": (_bands, list(product((10, 20, 50), (1, 1.5, 2, 2.5)))),
    "bandas, ruptura": (_breakout, list(product((10, 20, 50), (1, 1.5, 2, 2.5)))),
    "macd": (_macd, [(12, 26, 9), (6, 13, 5), (24, 52, 18), (5, 35, 5)]),
    "racha": (_streak, list(product((2, 3, 4, 5), (0, 5)))),
    "cierre en el rango": (_bar_position, list(product((0.1, 0.2, 0.3), (0.5, 0.7, 0.9)))),
    "cambio de mes": (_month_turn, list(product((1, 2, 4), (2, 3, 4)))),
}

# ── Rules that rank the symbols against each other ───────────────────

_SHARES = (0.05, 0.1, 0.2, 0.3)
_EVERY = (5, 21)

RANKINGS: dict[str, tuple[Callable[..., Array], list[tuple[float, ...]]]] = {
    "ranking, impulso": (_past_change, list(product((40, 60, 120, 250), (0, 20)))),
    "ranking, vuelta": (lambda i, days: -i.change(days), [(1,), (5,), (20,)]),
    "ranking, poca volatilidad": (lambda i, days: -i.volatility(days), [(20,), (60,), (250,)]),
    "ranking, cerca del máximo": (lambda i, days: i.panel.close / i.high(days), [(250,)]),
}


def configs(*, short: bool) -> list[Config]:
    """Every combination tried. ``short`` adds the versions that also sell short."""
    sides = (False, True) if short else (False,)
    found = [
        Config(name, params, trend, side)
        for name, (_, grid) in RULES.items()
        for params, trend, side in product(grid, (False, True), sides)
        if not (side and name == "cambio de mes")
    ]
    return found + [
        Config(name, (*params, share, every), trend, side)
        for name, (_, grid) in RANKINGS.items()
        for params, share, every, trend, side in product(
            grid, _SHARES, _EVERY, (False, True), sides
        )
    ]


# ── Trading them on vectorbt ─────────────────────────────────────────


def run(
    panel: Panel, chosen: list[Config], *, cost_bps: float, cash: Array, batch_cells: float = 4e6
) -> Array:
    """Daily return over cash of each config, one column per config.

    Each symbol gets the same share of the account every day. Money that isn't
    in a long position earns ``cash``.
    """
    indicators = _Indicators(panel)
    size = max(1, int(batch_cells / panel.close.size))
    result = np.empty((len(panel.days), len(chosen)))
    for ranking, short in product((False, True), (False, True)):
        where = [n for n, c in enumerate(chosen) if (c.is_ranking, c.short) == (ranking, short)]
        for start in range(0, len(where), size):
            part = where[start : start + size]
            trade = _trade_ranking if ranking else _trade_signals
            result[:, part] = trade(indicators, [chosen[n] for n in part], cost_bps, cash)
            gc.collect()  # portfolios hold cycles, and a few batches would fill the memory
    return result


def _trade_signals(i: _Indicators, part: list[Config], cost_bps: float, cash: Array) -> Array:
    import vectorbt as vbt  # noqa: PLC0415  (optional and slow to import)

    symbols = i.panel.close.shape[1]
    above = i.panel.close > i.mean(200)
    below = i.panel.close < i.mean(200)
    sides: dict[str, list[Array]] = {"entries": [], "exits": []}
    sides |= {"short_entries": [], "short_exits": []}
    for config in part:
        s = RULES[config.rule][0](i, *config.params)
        buy = s.buy & above if config.trend_filter else s.buy
        short = s.short & below if config.trend_filter else s.short
        # Both at once would cancel out, so leaving wins over entering again.
        sides["entries"].append(_next_day(buy & ~s.sell))
        sides["exits"].append(_next_day(s.sell))
        off = np.zeros_like(buy)
        sides["short_entries"].append(_next_day(short & ~s.cover) if config.short else off)
        sides["short_exits"].append(_next_day(s.cover) if config.short else off)
    portfolio = vbt.Portfolio.from_signals(
        np.tile(i.panel.close, len(part)),
        **{name: np.hstack(columns) for name, columns in sides.items()},
        price=np.tile(i.panel.open, len(part)),
        fees=cost_bps / 1e4,
        init_cash=1.0,
        freq="D",
    )
    if any(config.short for config in part):
        # A short left alone grows against its own money when the price rises, up
        # to losing more than all of it. Resizing every day keeps it at one to one.
        portfolio = vbt.Portfolio.from_orders(
            np.tile(i.panel.close, len(part)),
            size=np.sign(portfolio.assets().to_numpy()),
            size_type="targetpercent",
            price=np.tile(i.panel.open, len(part)),
            val_price=np.tile(i.panel.open, len(part)),
            fees=cost_bps / 1e4,
            init_cash=1.0,
            freq="D",
        )
    over_cash = _over_cash(portfolio, cash)
    return over_cash.reshape(len(over_cash), len(part), symbols).mean(2)


def _trade_ranking(i: _Indicators, part: list[Config], cost_bps: float, cash: Array) -> Array:
    import vectorbt as vbt  # noqa: PLC0415

    symbols = i.panel.close.shape[1]
    portfolio = vbt.Portfolio.from_orders(
        np.tile(i.panel.close, len(part)),
        size=np.hstack([ranking_weights(i, config) for config in part]),
        size_type="targetpercent",
        price=np.tile(i.panel.open, len(part)),
        val_price=np.tile(i.panel.open, len(part)),
        fees=cost_bps / 1e4,
        init_cash=1.0,
        cash_sharing=True,
        group_by=np.repeat(np.arange(len(part)), symbols),
        call_seq="auto",
        freq="D",
    )
    return _over_cash(portfolio, cash)


def ranking_weights(i: _Indicators, config: Config) -> Array:
    """Target weights on rebalancing days and NaN on the rest."""
    *params, share, every = config.params
    score = RANKINGS[config.rule][0](i, *params)
    rows, symbols = score.shape
    count = max(1, round(share * symbols))
    known = np.isfinite(score).all(1) & np.isfinite(i.mean(200)).all(1)
    rank = np.where(np.isfinite(score), score, 0).argsort(1, kind="stable").argsort(1)
    best, worst = rank >= symbols - count, rank < count
    if config.trend_filter:
        best &= i.panel.close > i.mean(200)
        worst &= i.panel.close < i.mean(200)
    weights = best / count
    if config.short:
        weights = (weights - worst / count) / 2
    due = known & (np.arange(rows) % int(every) == 0)
    weights = np.where(due[:, None], weights, np.nan)
    return np.vstack([np.full((1, symbols), np.nan), weights[:-1]])


def _over_cash(portfolio: Any, cash: Array) -> Array:
    value = pd.DataFrame(portfolio.value()).to_numpy()  # one group alone comes as a series
    before = np.vstack([np.ones((1, value.shape[1])), value[:-1]])
    held = portfolio.asset_value(group_by=False).to_numpy()
    groups = held.shape[1] // value.shape[1]
    longs = np.maximum(held, 0).reshape(len(held), -1, groups).sum(2)
    shorts = np.maximum(-held, 0).reshape(len(held), -1, groups).sum(2)
    # What was held last night pays today's interest.
    longs, shorts = (np.vstack([np.zeros((1, x.shape[1])), x[:-1]]) for x in (longs, shorts))
    return (value - before - longs * cash[:, None] - shorts * BORROW / 252) / before


def _next_day(condition: Array) -> Array:
    return np.vstack([np.zeros((1, condition.shape[1]), dtype=bool), condition[:-1]])


# ── Judging them ─────────────────────────────────────────────────────


def alpha(returns: Array, benchmark: Array, beta: Array | None = None) -> tuple[Array, Array]:
    """What each column earns beyond its share of the market, and that share."""
    if beta is None:
        centred = benchmark - benchmark.mean()
        beta = centred @ returns / (centred @ centred)
    return returns - np.outer(benchmark, beta), beta


def t_stat(returns: Array) -> Array:
    spread = returns.std(0, ddof=1)
    return np.where(
        spread > 1e-9, returns.mean(0) / np.maximum(spread, 1e-9) * np.sqrt(len(returns)), 0
    )


def best_by_luck(
    returns: Array, *, simulations: int = 2000, block: float = 20, seed: int = 0
) -> Array:
    """Best t of all columns in worlds where none has an edge (White's reality check).

    Each world draws blocks of days, the same for every column, so rules that
    resemble each other count as few and the bad weeks stay together.
    """
    days = len(returns)
    centred = returns - returns.mean(0)
    spread = returns.std(0, ddof=1)
    centred = np.where(spread > 1e-9, centred / np.maximum(spread, 1e-9), 0).astype(np.float32)
    best = []
    for counts in _resampled_days(days, simulations, block, np.random.default_rng(seed)):
        # The spread of each world, not the real one: a rule that hardly ever trades
        # would otherwise look brilliant whenever its one good day comes up often.
        mean = counts @ centred / days
        spread = np.sqrt(np.maximum(counts @ centred**2 / days - mean**2, 0))
        t = np.where(spread > 1e-3, mean / np.maximum(spread, 1e-3), 0) * np.sqrt(days)
        best.append(t.max(1))
    return np.concatenate(best)


def _resampled_days(
    days: int, simulations: int, block: float, rng: np.random.Generator
) -> Iterator[Array]:
    """How often each day appears in each world, by batches (stationary bootstrap)."""
    for start in range(0, simulations, 200):
        rows = min(200, simulations - start)
        jump = rng.random((rows, days)) < 1 / block
        jump[:, 0] = True
        begin = rng.integers(0, days, (rows, days))
        position = np.arange(days)
        last = np.maximum.accumulate(np.where(jump, position, 0), axis=1)
        chosen = (np.take_along_axis(begin, last, 1) + position - last) % days
        flat = (chosen + np.arange(rows)[:, None] * days).ravel()
        yield np.bincount(flat, minlength=rows * days).reshape(rows, days).astype(np.float32)
