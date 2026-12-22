"""The daily strategies of Chan, ch. 4 and 6: no peeking, and money adds up."""

from __future__ import annotations

from functools import partial

import numpy as np
import pytest

from backtest import daily

STRATEGIES = [
    partial(daily.trend, short=True),
    partial(daily.trend, short=False),
    partial(daily.strongest, count=2),
    partial(daily.strongest, count=2, short=False),
    daily.laggards,
    daily.laggards_at_open,
    partial(daily.gap, short=False),
    partial(daily.gap, short=True),
    daily.pair,
]


def market(rows=600, symbols=6, drift=0.0, seed=1):
    rng = np.random.default_rng(seed)
    gap = 1 + rng.normal(drift, 0.01, (rows, symbols))
    session = 1 + rng.normal(drift, 0.01, (rows, symbols))
    close = 100 * np.cumprod(gap * session, axis=0)
    opening = close / session
    days = np.datetime64("2015-01-01") + np.arange(rows)
    high, low = np.maximum(opening, close) * 1.002, np.minimum(opening, close) * 0.998
    return daily.Panel(days, tuple("ABCDEF"[:symbols]), opening, high, low, close)


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_positions_only_use_prices_already_known(strategy):
    symbols = 2 if strategy is daily.pair else 6
    real, cut = market(symbols=symbols), 450
    other = market(symbols=symbols, seed=2)
    # Everything after the open of the day `cut` is different.
    mixed = daily.Panel(
        real.days,
        real.symbols,
        np.r_[real.open[: cut + 1], other.open[cut + 1 :]],
        *(np.r_[a[:cut], b[cut:]] for a, b in zip(
            (real.high, real.low, real.close), (other.high, other.low, other.close), strict=True
        )),
    )  # fmt: skip
    before, after = strategy(real), strategy(mixed)
    assert np.abs(before.intraday).sum() > 0
    np.testing.assert_allclose(before.intraday[: cut + 1], after.intraday[: cut + 1])
    np.testing.assert_allclose(before.overnight[: cut + 1], after.overnight[: cut + 1])


def test_account_matches_a_ledger_kept_by_hand():
    panel = market(rows=80, symbols=3)
    rng = np.random.default_rng(3)
    positions = daily.Positions(rng.uniform(-0.4, 0.4, (80, 3)), rng.uniform(-0.4, 0.4, (80, 3)))
    got = daily.account_returns(panel, positions, cost_bps=5, borrow=0.0252, cash=0.0001)
    for t in range(1, 79):
        result = 0.0
        for i in range(3):
            night, day = positions.overnight[t, i], positions.intraday[t, i]
            result += night * (panel.open[t, i] / panel.close[t - 1, i] - 1)
            result += day * (panel.close[t, i] / panel.open[t, i] - 1)
            result -= 0.0005 * (abs(day - night) + abs(positions.overnight[t + 1, i] - day))
            result -= 0.0001 * max(-night, 0)
        result += 0.0001 * max(1 - sum(max(w, 0) for w in positions.overnight[t]), 0)
        assert got[t] == pytest.approx(result)


def test_trend_wins_in_a_trend_and_not_once_prices_are_shuffled():
    rows, wave = 3000, np.sin(np.arange(3000) / 250)[:, None] * 0.002
    noise = np.random.default_rng(5).normal(0, 0.005, (rows, 1))
    close = 100 * np.cumprod(1 + wave + noise, axis=0)
    opening = np.r_[close[:1], close[:-1]]
    panel = daily.Panel(
        np.datetime64("2010-01-01") + np.arange(rows), ("A",), opening, close, close, close
    )

    def result(prices):
        positions = daily.trend(prices, short=True)
        return daily.account_returns(prices, positions, cost_bps=0, borrow=0, cash=0).mean()

    shuffled = [result(panel.shuffled(seed)) for seed in range(50)]
    assert result(panel) > max(shuffled)


def test_shuffling_keeps_the_returns_and_the_link_between_symbols():
    panel = market()
    fake = panel.shuffled(1)
    for name in ("overnight", "intraday"):
        real, mixed = getattr(panel, name)[1:], getattr(fake, name)[1:]
        assert not np.allclose(real, mixed)
        order, other = real[:, 0].argsort(), mixed[:, 0].argsort()
        np.testing.assert_allclose(real[order], mixed[other], atol=1e-12)


def test_gap_buys_the_deepest_and_sells_the_same_day():
    panel = market(symbols=6)
    chosen = daily.gap(panel, short=False, count=1)
    assert not chosen.overnight.any()
    assert set(np.unique(chosen.intraday)) == {0.0, 1.0}
    assert chosen.intraday.sum(1).max() == 1


def test_a_symbol_without_the_whole_period_is_refused(tmp_path):
    for symbol, first in (("OLD", 1), ("NEW", 15)):
        lines = [f"2020-01-{day:02},1,2,0.5,1.5" for day in range(first, 31)]
        (tmp_path / f"{symbol}.csv").write_text("\n".join(["day,open,high,low,close", *lines]))
    with pytest.raises(ValueError, match="NEW"):
        daily.load_panel(tmp_path, ["OLD", "NEW"], "2020-01-01", "2020-02-01")
    panel = daily.load_panel(tmp_path, ["OLD"], "2020-01-01", "2020-01-11")
    assert len(panel.days) == 10
