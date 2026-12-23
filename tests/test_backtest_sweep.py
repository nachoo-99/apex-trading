"""The wide search on vectorbt: right accounts, no peeking, luck accounted for."""

from __future__ import annotations

import numpy as np
import pytest

from backtest import daily, sweep

pytest.importorskip("vectorbt")


def market(rows=700, symbols=5, seed=1):
    rng = np.random.default_rng(seed)
    gap, session = (1 + rng.normal(0.0002, 0.01, (rows, symbols)) for _ in range(2))
    close = 100 * np.cumprod(gap * session, axis=0)
    opening = close / session
    days = np.datetime64("2015-01-01") + np.arange(rows)
    high, low = np.maximum(opening, close) * 1.002, np.minimum(opening, close) * 0.998
    return daily.Panel(days, tuple("ABCDE"[:symbols]), opening, high, low, close)


def one_per_rule():
    chosen = {}
    for config in sweep.configs(short=True):
        chosen.setdefault((config.rule, config.short), config)
    return list(chosen.values())


@pytest.mark.parametrize("short", [False, True])
def test_vectorbt_agrees_with_our_own_accounts(short):
    """Moving averages, kept by hand from their rules and traded by account_returns."""
    panel = market(symbols=1)
    config = sweep.Config("cruce de medias", (10, 50), trend_filter=False, short=short)
    cash = np.full(len(panel.days), 0.0001)
    got = sweep.run(panel, [config], cost_bps=0, cash=cash)[:, 0]

    x = panel.close[:, 0]
    side = np.zeros(len(x))
    for t in range(49, len(x)):
        up = x[t - 9 : t + 1].mean() > x[t - 49 : t + 1].mean()
        side[t] = 1 if up else -1 if short else 0
    decided = side[:, None]
    held = daily.Positions(
        np.r_[np.zeros((2, 1)), decided[:-2]], np.r_[np.zeros((1, 1)), decided[:-1]]
    )
    longs = np.maximum(held.overnight[:, 0], 0)
    night, session = held.overnight * panel.overnight, held.intraday * panel.intraday
    want = ((1 + night) * (1 + session))[:, 0] - 1 - longs * cash
    if short:
        shorts = np.maximum(-held.overnight[:, 0], 0)
        # A short is resized at each open, so within a day it can drift a little.
        np.testing.assert_allclose(got, want - shorts * sweep.BORROW / 252, atol=2e-3)
    else:
        np.testing.assert_allclose(got, want, atol=1e-9)


def test_costs_are_charged_on_every_trade():
    panel = market(symbols=1)
    config = sweep.Config("cruce de medias", (10, 50), trend_filter=False, short=False)
    cash = np.zeros(len(panel.days))
    free, paid = (
        np.log1p(sweep.run(panel, [config], cost_bps=c, cash=cash)).sum() for c in (0, 10)
    )
    up = panel.close[:, 0]
    fast = np.convolve(up, np.ones(10) / 10, "valid")[40:]
    slow = np.convolve(up, np.ones(50) / 50, "valid")
    above = np.r_[False, (fast > slow)[:-1]]
    trades = np.abs(np.diff(above.astype(int))).sum()
    assert free - paid == pytest.approx(trades * 0.001, rel=0.02)


def test_no_rule_sees_the_future():
    real, other, cut = market(), market(seed=2), 500
    mixed = daily.Panel(
        real.days,
        real.symbols,
        *(
            np.r_[getattr(real, k)[:cut], getattr(other, k)[cut:]]
            for k in ("open", "high", "low", "close")
        ),
    )
    chosen, cash = one_per_rule(), np.zeros(len(real.days))
    before, after = (sweep.run(p, chosen, cost_bps=2, cash=cash) for p in (real, mixed))
    assert (np.abs(before).sum(0) > 0).all()
    np.testing.assert_allclose(before[:cut], after[:cut], atol=1e-12)


def test_the_best_of_many_useless_rules_is_not_a_discovery():
    noise = np.random.default_rng(3).normal(0, 0.01, (1000, 300))
    luck = sweep.best_by_luck(noise, simulations=400)
    assert (luck >= sweep.t_stat(noise).max()).mean() > 0.05
    assert sweep.t_stat(noise).max() > 2  # and it would have looked good alone
    noise[:, 7] += 0.0025
    assert (luck >= sweep.t_stat(noise).max()).mean() < 0.01


def test_alpha_takes_out_the_market():
    rng = np.random.default_rng(4)
    benchmark = rng.normal(0.001, 0.01, 2000)
    left, beta = sweep.alpha(np.c_[benchmark * 0.5, benchmark * 2 + 0.001], benchmark)
    np.testing.assert_allclose(beta, [0.5, 2])
    np.testing.assert_allclose(left.mean(0), [0, 0.001], atol=1e-12)


def test_a_config_gives_the_same_alone_and_in_a_crowd():
    """The exam runs the finalists one at a time, and the search all together."""
    panel, chosen = market(), one_per_rule()
    cash = np.full(len(panel.days), 0.0001)
    together = sweep.run(panel, chosen, cost_bps=2, cash=cash)
    alone = [sweep.run(panel, [config], cost_bps=2, cash=cash)[:, 0] for config in chosen]
    np.testing.assert_allclose(together, np.column_stack(alone), atol=1e-12)
