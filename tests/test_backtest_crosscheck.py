"""Momentum written again from its documented rules and traded by vectorbt.

If the replay had a bug in signals, timing, stops or costs, the two would
disagree. Needs ``uv sync --extra backtest``; skipped otherwise.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import numpy as np
import pytest

from backtest.data import merge
from backtest.replay import Replay, replay
from config import get_settings
from feeds.aggregator import Bar

vbt = pytest.importorskip("vectorbt")
pd = pytest.importorskip("pandas")

COST_BPS = 7
START = datetime(2026, 1, 5, tzinfo=UTC)


def _market(count: int, seed: int) -> list[Bar]:
    """Random hourly bars with gaps between them and room above and below."""
    rng = random.Random(seed)
    price, bars = 100.0, []
    for hour in range(count):
        open_ = price * (1 + rng.gauss(0, 0.001))
        close = open_ * (1 + rng.gauss(0, 0.006))
        high = max(open_, close) * (1 + abs(rng.gauss(0, 0.002)))
        low = min(open_, close) * (1 - abs(rng.gauss(0, 0.002)))
        begin = START + timedelta(hours=hour)
        prices = [Decimal(f"{p:.4f}") for p in (open_, high, low, close)]
        bars.append(Bar("SPY", *prices, 1, begin, begin + timedelta(hours=1)))
        price = close
    return bars


def _signals(frame: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    """Bars at whose close momentum buys and sells, straight from its rules."""
    close, high, low = frame["close"], frame["high"], frame["low"]
    gap = close.ewm(span=12, adjust=False).mean() - close.ewm(span=26, adjust=False).mean()
    before = close.shift()
    true_range = pd.concat([high - low, (high - before).abs(), (low - before).abs()], axis=1)
    atr = true_range.max(axis=1).where(before.notna()).rolling(14).mean()
    up, down = high.diff(), -low.diff()
    plus = up.where((up > down) & (up > 0), 0.0).rolling(14).sum()
    minus = down.where((down > up) & (down > 0), 0.0).rolling(14).sum()
    strength = ((plus - minus).abs() / (plus + minus) * 100).fillna(0)
    crossed_up = (gap.shift() <= 0) & (gap > 0)
    crossed_down = (gap.shift() >= 0) & (gap < 0)

    entries = np.zeros(len(frame), dtype=bool)
    exits = np.zeros(len(frame), dtype=bool)
    stop = None
    for i in range(26, len(frame)):  # the slow average needs 26 bars, the cross one more
        if stop is not None:
            if close[i] <= stop or crossed_down[i]:
                exits[i], stop = True, None
        elif crossed_up[i] and strength[i] >= 25:
            entries[i], stop = True, close[i] - 2 * atr[i]
    return entries, exits


@pytest.mark.parametrize("seed", range(4))
async def test_momentum_matches_vectorbt(seed: int) -> None:
    bars = _market(3000, seed)
    settings = get_settings()
    momentum = settings.strategies["momentum"]
    settings = settings.model_copy(update={"strategies": {"momentum": momentum}})
    bot = Replay(settings, cost_bps=COST_BPS, rearm="off")
    await replay(merge([bars]), [bot])

    frame = pd.DataFrame(
        {name: [float(getattr(b, name)) for b in bars] for name in ("open", "high", "low", "close")}
    )
    entries, exits = _signals(frame)
    portfolio = vbt.Portfolio.from_signals(
        frame["close"].iloc[:-1],
        entries=pd.Series(entries[:-1]),
        exits=pd.Series(exits[:-1]),
        price=frame["open"].shift(-1).iloc[:-1],  # fill at the next open
        slippage=COST_BPS / 1e4,
        size=1.0,
        init_cash=1e6,
        freq="1h",
    )
    theirs = portfolio.trades.records
    theirs = theirs[theirs["status"] == 1]  # closed

    ours = bot.result.trades
    assert len(ours) > 20
    closes = {b.bucket_end: i for i, b in enumerate(bars)}
    assert [closes[t.entry_time] for t in ours] == theirs["entry_idx"].tolist()
    assert [closes[t.exit_time] for t in ours] == theirs["exit_idx"].tolist()
    returns = [
        float(t.realized_pnl / (t.entry_price * t.entry_quantity)) for t in ours
    ]
    assert returns == pytest.approx(theirs["return"].tolist(), abs=1e-9)
