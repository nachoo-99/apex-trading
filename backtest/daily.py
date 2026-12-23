"""Portfolios rebalanced once or twice a day: the strategies of Chan, ch. 4 and 6.

The bot can't run these yet, so there is no live code to drive. A strategy is a
function that turns daily prices into positions, and it fixes when each position
can be known:

- ``overnight[t]`` is held from the close of day ``t-1`` to the open of day ``t``.
- ``intraday[t]`` is held from the open of day ``t`` to its close.

Positions are fractions of the account, negative when short. The parameters are
the book's. They were not tuned on these prices.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    Array = np.ndarray


@dataclass(slots=True, frozen=True)
class Panel:
    """Adjusted prices, one row per day and one column per symbol, without gaps."""

    days: Array
    symbols: tuple[str, ...]
    open: Array
    high: Array
    low: Array
    close: Array

    @property
    def overnight(self) -> Array:
        """Return from the previous close to the open. Zero on the first day."""
        returns = np.zeros_like(self.close)
        returns[1:] = self.open[1:] / self.close[:-1] - 1
        return returns

    @property
    def intraday(self) -> Array:
        return np.asarray(self.close / self.open - 1)

    def shuffled(self, seed: int) -> Panel:
        """A market with the same nights and the same sessions in another order.

        All symbols move together, so the link between them stays. Nights and
        sessions are reordered apart, because some strategies bet on what follows
        a gap within the day. Any pattern in the sequence is gone.
        """
        rng = np.random.default_rng(seed)
        rows = len(self.days)
        nights = np.r_[0, 1 + rng.permutation(rows - 1)]
        sessions = np.r_[0, 1 + rng.permutation(rows - 1)]
        gap, session = 1 + self.overnight[nights], 1 + self.intraday[sessions]
        close = self.close[0] * np.cumprod(gap * session, axis=0)
        opening = close / session
        high, low = ((side / self.open)[sessions] for side in (self.high, self.low))
        return Panel(self.days, self.symbols, opening, opening * high, opening * low, close)


@dataclass(slots=True, frozen=True)
class Positions:
    overnight: Array
    intraday: Array

    def shifted(self, days: int, *, start: int = 0) -> Positions:
        """The positions from ``start`` on, held for as long, on other days."""
        return Positions(
            *(
                np.r_[held[:start], np.roll(held[start:], days, 0)]
                for held in (self.overnight, self.intraday)
            )
        )


def load_panel(folder: Path, symbols: Sequence[str], start: str, end: str) -> Panel:
    """Days on which every symbol traded. Symbols without the whole period are an error."""
    tables = {s: _read(folder / f"{s}.csv", start, end) for s in symbols}
    longest = max(len(t) for t in tables.values())
    short = [s for s, t in tables.items() if len(t) < longest * 0.98]
    if short:
        raise ValueError(f"no prices for the whole period: {', '.join(short)}")
    days = sorted(set.intersection(*(set(t) for t in tables.values())))
    prices = np.array([[tables[s][day] for s in symbols] for day in days])
    return Panel(
        np.array(days, dtype="datetime64[D]"),
        tuple(symbols),
        prices[..., 0],
        # A few rows of the source have a low above the open or the close.
        prices.max(axis=2),
        prices.min(axis=2),
        prices[..., 3],
    )


def _read(path: Path, start: str, end: str) -> dict[str, tuple[float, ...]]:
    with path.open(newline="") as file:
        return {
            row["day"]: tuple(float(row[k]) for k in ("open", "high", "low", "close"))
            for row in csv.DictReader(file)
            if start <= row["day"] < end
        }


def cash_returns(folder: Path, days: Array) -> Array:
    """What idle cash earned since the previous day: the 13-week US Treasury bill."""
    with (folder / "^IRX.csv").open(newline="") as file:
        rates = [(row["day"], float(row["close"])) for row in csv.DictReader(file)]
    known = np.array([day for day, _ in rates], dtype="datetime64[D]")
    yearly = np.array([rate for _, rate in rates]) / 100
    # The rate known the day before, because the interest is for the days just past.
    latest = yearly[np.maximum(np.searchsorted(known, days) - 1, 0)]
    waited = np.r_[0, np.diff(days).astype(int)]
    return np.asarray(latest * waited / 365)


def account_returns(
    panel: Panel, positions: Positions, *, cost_bps: float, borrow: float, cash: Array | float
) -> Array:
    """Daily result of the account after costs.

    ``cost_bps`` is paid on everything bought or sold. ``borrow`` is the yearly
    fee on shorts. Money that isn't in long positions earns ``cash``, and the
    proceeds of a short sale earn nothing, as in a retail account.
    """
    night, session = positions.overnight, positions.intraday
    at_open = np.abs(session - night).sum(1)
    at_close = np.abs(np.r_[night[1:], session[-1:]] - session).sum(1)
    gains = (night * panel.overnight).sum(1) + (session * panel.intraday).sum(1)
    shorts = np.maximum(-night, 0).sum(1)
    longs = np.maximum(night, 0).sum(1)
    costs = (at_open + at_close) * cost_bps / 1e4 + shorts * borrow / 252
    return np.asarray(gains - costs + np.maximum(1 - longs, 0) * cash)


# ── Chapter 6: momentum between days ─────────────────────────────────


def trend(panel: Panel, *, short: bool, lookback: int = 250, hold: int = 25) -> Positions:
    """Example 6.1. Long what rose in the last year, short (or out of) what fell.

    Each day places 1/``hold`` of the money and keeps it for ``hold`` days.
    """
    rose = np.zeros_like(panel.close)
    rose[lookback:] = np.sign(panel.close[lookback:] - panel.close[:-lookback])
    if not short:
        rose = np.maximum(rose, 0)
    return _next_open(_hold(rose / panel.close.shape[1], hold))


def strongest(
    panel: Panel, *, count: int, short: bool = True, lookback: int = 252, hold: int = 25
) -> Positions:
    """Example 6.2. Long the best of the last year against the worst.

    Without ``short``, only the best, and the rest of the time in cash: an account
    that can't short also skips the ones that fell.
    """
    past = np.zeros_like(panel.close)
    past[lookback:] = panel.close[lookback:] / panel.close[:-lookback]
    rank = past.argsort(1, kind="stable").argsort(1)
    chosen = (rank >= past.shape[1] - count).astype(float) - (rank < count)
    chosen[:lookback] = 0
    if not short:
        chosen = np.where(past > 1, np.maximum(chosen, 0), 0) * 2
    return _next_open(_hold(chosen / (2 * count), hold))


# ── Chapter 4: mean reversion ────────────────────────────────────────


def laggards(panel: Panel) -> Positions:
    """Example 4.3. At each close, long what fell more than the average, short the rest.

    As in the book, it trades at the same close that gives the signal.
    """
    change = np.zeros_like(panel.close)
    change[1:] = panel.close[1:] / panel.close[:-1] - 1
    held = _shift(_against_average(change))
    return Positions(held, held)


def laggards_at_open(panel: Panel) -> Positions:
    """Example 4.4. The same with the opening gap, closed at the end of the day.

    It trades at the same open that gives the signal, which is not quite possible.
    """
    return Positions(np.zeros_like(panel.close), _against_average(panel.overnight))


def gap(panel: Panel, *, short: bool, count: int = 10) -> Positions:
    """Example 4.1 and its mirror. Buy the open of stocks that gap down in an uptrend.

    The gap goes from yesterday's low to the open and must exceed one standard
    deviation of 90 daily returns. The open must be above the 20-day average. The
    mirror shorts gaps up from yesterday's high in stocks below their average.
    """
    change = np.zeros_like(panel.close)
    change[1:] = panel.close[1:] / panel.close[:-1] - 1
    spread = np.full_like(change, np.nan)
    spread[90:] = _rolling_std(change, 90)[89:-1]
    average = np.full_like(change, np.nan)
    average[20:] = _rolling_mean(panel.close, 20)[19:-1]
    edge = np.full_like(change, np.nan)
    edge[1:] = (panel.high if short else panel.low)[:-1]
    size = panel.open / edge - 1
    if short:
        candidates = (size > spread) & (panel.open < average)
        size = -size
    else:
        candidates = (size < -spread) & (panel.open > average)
    order = np.where(candidates, size, np.inf)
    rank = order.argsort(1, kind="stable").argsort(1)
    chosen = (candidates & (rank < count)) / count
    return Positions(np.zeros_like(chosen), -chosen if short else chosen)


def pair(panel: Panel, *, lookback: int = 20) -> Positions:
    """Two related funds. Bet on the gap between them closing (bands of ch. 3).

    The hedge is a regression on the last ``lookback`` days. It enters when the
    gap is one standard deviation from its average and leaves at the average.
    """
    y, x = panel.close[:, 0], panel.close[:, 1]
    windows = np.lib.stride_tricks.sliding_window_view
    wy, wx = windows(y, lookback), windows(x, lookback)
    dx = wx - wx.mean(1, keepdims=True)
    hedge = (dx * wy).sum(1) / (dx**2).sum(1)
    spread = wy - hedge[:, None] * wx
    score = (spread[:, -1] - spread.mean(1)) / spread.std(1, ddof=1)
    held = np.zeros_like(panel.close)
    side = 0
    for i, (z, h) in enumerate(zip(score, hedge, strict=True), start=lookback - 1):
        if side * z >= 0:
            side = 0
        if abs(z) > 1:
            side = -int(np.sign(z))
        legs = side * np.array([y[i], -h * x[i]])
        held[i] = legs / max(np.abs(legs).sum(), 1e-12)
    return _next_open(held)


def buy_and_hold(panel: Panel) -> Positions:
    """The same money in every symbol, rebalanced daily and at no cost."""
    held = np.full_like(panel.close, 1 / panel.close.shape[1])
    return Positions(held, held)


# ── Building blocks ──────────────────────────────────────────────────


def _next_open(decided: Array) -> Positions:
    """Decided after the close of a day, traded at the next open."""
    return Positions(_shift(_shift(decided)), _shift(decided))


def _shift(values: Array) -> Array:
    moved = np.zeros_like(values)
    moved[1:] = values[:-1]
    return moved


def _hold(daily: Array, days: int) -> Array:
    total = np.cumsum(daily, axis=0)
    total[days:] -= total[:-days].copy()
    return np.asarray(total / days)


def _against_average(change: Array) -> Array:
    distance = change - change.mean(1, keepdims=True)
    gross = np.abs(distance).sum(1, keepdims=True)
    return np.asarray(-distance / np.where(gross > 0, gross, 1))


def _rolling_mean(values: Array, days: int) -> Array:
    total = np.cumsum(values, axis=0)
    total[days:] -= total[:-days].copy()
    return np.asarray(total / days)


def _rolling_std(values: Array, days: int) -> Array:
    mean = _rolling_mean(values, days)
    square = _rolling_mean(values**2, days)
    return np.asarray(np.sqrt(np.maximum(square - mean**2, 0) * days / (days - 1)))
