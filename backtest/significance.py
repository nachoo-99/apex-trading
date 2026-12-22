"""Could luck explain the result? The three tests of Chan, *Algorithmic Trading*, ch. 1.

Each one asks how often a strategy without any skill would do at least as well:

1. **Gaussian.** Daily returns are normal with mean zero.
2. **Shuffled prices.** The strategy runs on made-up markets whose bars are the
   real ones in another order. The distribution of returns is the same, and any
   pattern in their sequence is gone.
3. **Random entries.** The same number of long and short trades, held for the
   same time, start at random moments of the real prices.

Chan draws the prices of test 2 from a Pearson distribution with the four moments
of the real ones. Reordering keeps every moment, and also the shape of the bars,
the time of day they belong to and the link between symbols.
"""

from __future__ import annotations

import math
import random
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

import numpy as np

from feeds.aggregator import Bar
from models import Side

if TYPE_CHECKING:
    from collections.abc import Sequence

    from models import Trade

_CENT = Decimal("0.0001")


def gaussian_p(daily: Sequence[float]) -> float:
    """Chance of a mean this high if the true daily mean were zero."""
    returns = np.asarray(daily)
    spread = returns.std(ddof=1) if len(returns) > 1 else 0.0
    if spread == 0:
        return 1.0
    return 0.5 * math.erfc(returns.mean() / spread * math.sqrt(len(returns)) / math.sqrt(2))


def empirical_p(simulated: Sequence[float], observed: float) -> float:
    """Share of simulations at least as good. Never zero: the real one counts too."""
    return (sum(value >= observed for value in simulated) + 1) / (len(simulated) + 1)


def shuffle_bars(series: Sequence[Sequence[Bar]], seed: int) -> list[list[Bar]]:
    """The same bars of every symbol in another order, chained into new prices.

    A bar only trades places with bars of the same time of day, because opening
    gaps and quiet hours are not patterns to destroy. All symbols move together.
    Times that some symbol lacks are left out.
    """
    by_time = [{bar.bucket_start: bar for bar in bars} for bars in series]
    times = sorted(set.intersection(*(set(bars) for bars in by_time)))
    slots: dict[tuple[int, int], list[int]] = defaultdict(list)
    for i, moment in enumerate(times[1:], start=1):
        slots[(moment.hour, moment.minute)].append(i)
    source = list(range(len(times)))
    rng = random.Random(seed)
    for places in slots.values():
        for place, origin in zip(places, rng.sample(places, len(places)), strict=True):
            source[place] = origin

    shuffled = []
    for bars in by_time:
        out = [bars[times[0]]]
        last = float(out[0].close)
        for i, moment in enumerate(times[1:], start=1):
            bar = bars[times[source[i]]]
            scale = last / float(bars[times[source[i] - 1]].close)
            prices = [
                Decimal(float(p) * scale).quantize(_CENT)
                for p in (bar.open, bar.high, bar.low, bar.close)
            ]
            place = bars[moment]
            out.append(
                Bar(bar.symbol, *prices, bar.volume, place.bucket_start, place.bucket_end)
            )
            last = float(bar.close) * scale
        shuffled.append(out)
    return shuffled


@dataclass(slots=True)
class RandomEntries:
    """Sums of trade returns before costs: the real one and one per simulation.

    Real and random trades pay the same costs, so leaving them out changes nothing.
    """

    count: int
    observed: float
    simulated: np.ndarray

    def __add__(self, other: RandomEntries) -> RandomEntries:
        return RandomEntries(
            self.count + other.count,
            self.observed + other.observed,
            self.simulated + other.simulated,
        )

    @property
    def p_value(self) -> float:
        # Rounding must not decide between a random draw and an identical real one.
        slack = 1e-9 * max(self.count, 1)
        return empirical_p(self.simulated.tolist(), self.observed - slack)


def random_entries(
    trades: Sequence[Trade], series: Sequence[Sequence[Bar]], *, simulations: int, seed: int
) -> RandomEntries:
    """Move every trade to random moments, keeping symbol, side and duration."""
    rng = np.random.default_rng(seed)
    total = RandomEntries(0, 0.0, np.zeros(simulations))
    for bars in series:
        opens = np.array([float(bar.open) for bar in bars])
        # An order sent at the close of a bar fills at the open of the next one.
        fills = {bar.bucket_end: i + 1 for i, bar in enumerate(bars)}
        for trade in trades:
            if trade.symbol != bars[0].symbol or trade.exit_time is None:
                continue
            start, end = fills[trade.entry_time], fills[trade.exit_time]
            sign = 1 if trade.side == Side.BUY else -1
            held = end - start
            begins = rng.integers(1, len(opens) - held, size=simulations)
            total.count += 1
            total.observed += sign * (opens[end] / opens[start] - 1)
            total.simulated += sign * (opens[begins + held] / opens[begins] - 1)
    return total
