"""The backtest: no look-ahead, honest costs, simulated time and the brake."""

from __future__ import annotations

import gzip
import io
import json
import random
import urllib.error
import zipfile
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import pairwise
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import numpy as np
import pytest

from backtest.data import check_bars, load_bars, merge, resample
from backtest.replay import Replay, ReplayResult, SharedFeatures, replay
from backtest.report import check_model, max_drawdown, net_bps, performance, trade_stats
from backtest.significance import gaussian_p, random_entries, shuffle_bars
from config import Settings, get_settings
from feeds.aggregator import Bar
from models import Side, Signal, SignalAction, Trade, TradeStatus
from scripts import download_alpaca_bars
from scripts.backtest import Job, PeriodResult, _prepare, _walk_forward

if TYPE_CHECKING:
    from pathlib import Path

START = datetime(2026, 1, 5, tzinfo=UTC)


def _bar(minute: int, open_: str, close: str, symbol: str = "AAPL") -> Bar:
    begin = START + timedelta(minutes=minute)
    o, c = Decimal(open_), Decimal(close)
    return Bar(symbol, o, max(o, c), min(o, c), c, 1, begin, begin + timedelta(minutes=1))


def _walk(minutes: int, seed: int = 3, symbol: str = "AAPL") -> list[Bar]:
    rng = random.Random(seed)
    price, bars = 100.0, []
    for minute in range(minutes):
        after = price * (1 + rng.gauss(0, 0.001))
        bars.append(_bar(minute, f"{price:.4f}", f"{after:.4f}", symbol))
        price = after
    return bars


def _settings(**rules: Any) -> Settings:
    settings = get_settings()
    updated = settings.risk.model_copy(
        update={"rules": settings.risk.rules.model_copy(update=rules)}
    )
    return settings.model_copy(update={"risk": updated})


def _enter(stop: str = "98") -> Signal:
    return Signal(
        strategy_id="momentum",
        symbol="AAPL",
        action=SignalAction.ENTER_LONG,
        confidence=0.8,
        target_price=Decimal("100"),
        stop_loss=Decimal(stop),
    )


async def _lose_once(bot: Replay, minute: int) -> bool:
    """Try to enter at 100 and get stopped at 90. False if the entry was refused."""
    await bot.step(_bar(minute, "100", "100"), _bar(minute + 1, "100", "100"))
    result = await bot._engine.process_signal(_enter(), reference_price=Decimal("100"))
    await bot.step(_bar(minute + 1, "100", "90"), _bar(minute + 2, "90", "90"))
    return result.submitted


async def test_fills_at_next_open_with_costs_on_both_sides() -> None:
    bot = Replay(_settings(), cost_bps=10)
    await bot.step(_bar(0, "99", "100"), _bar(1, "101", "101"))
    await bot._engine.process_signal(_enter(), reference_price=Decimal("100"))
    await bot.step(_bar(1, "101", "97"), _bar(2, "95", "95"))

    (trade,) = bot.result.trades
    assert trade.entry_price == Decimal("101") * Decimal("1.001")
    assert trade.exit_price == Decimal("95") * Decimal("0.999")
    assert trade.entry_time == START + timedelta(minutes=1)
    assert trade.exit_time == START + timedelta(minutes=2)


async def test_later_prices_do_not_change_earlier_trades() -> None:
    bars = _walk(1500)
    changed = bars[:1000] + [
        _bar(1000 + i, "300", "300") for i in range(500)
    ]
    results = []
    for series in (bars, changed):
        bot = Replay(_settings(), rearm="off")
        await replay(merge([series]), [bot])
        cut = START + timedelta(minutes=999)
        results.append(
            [(t.entry_time, t.realized_pnl) for t in bot.result.trades if t.exit_time <= cut]
        )
    assert len(results[0]) > 5
    assert results[0] == results[1]


async def test_cooldown_runs_on_the_time_of_the_bars() -> None:
    bot = Replay(_settings(cooldown_after_loss_minutes=15))
    assert await _lose_once(bot, 0)
    assert not await _lose_once(bot, 10)
    assert await _lose_once(bot, 20)


@pytest.mark.parametrize(("rearm", "trades"), [("daily", 3), ("never", 2), ("off", 4)])
async def test_loss_brake_policies(rearm: Any, trades: int) -> None:
    bot = Replay(_settings(max_consecutive_losses=2, cooldown_after_loss_minutes=0), rearm=rearm)
    for minute in (0, 10, 20, 24 * 60):  # the last one is on the next day
        await _lose_once(bot, minute)
    assert len(bot.result.trades) == trades
    assert len(bot.result.trips) == (0 if rearm == "off" else 1)


async def test_shared_features_give_the_same_trades() -> None:
    bars = merge([_walk(1500), _walk(1500, seed=4, symbol="SPY")])
    shared = SharedFeatures()
    bots = [Replay(_settings(), rearm="off", cost_bps=2, shared=s) for s in (None, shared, shared)]
    await replay(bars, bots)
    alone, *together = ([net_bps(t) for t in b.result.trades] for b in bots)
    assert alone
    assert together == [alone, alone]


async def test_spot_accounts_never_go_short() -> None:
    bot = Replay(_settings(), rearm="off", allow_short=False)
    await replay(merge([_walk(3000)]), [bot])
    assert bot.result.trades
    assert {t.side for t in bot.result.trades} == {Side.BUY}


def test_load_reads_binance_and_alpaca_files(tmp_path: Path) -> None:
    january = int(START.timestamp())
    with zipfile.ZipFile(tmp_path / "BTCUSDT-1m-2026-01.zip", "w") as archive:
        rows = [f"{(january + 60 * i) * 10**6},1,3,0.5,{i + 1},7.5,0" for i in (1, 0)]
        archive.writestr("BTCUSDT-1m-2026-01.csv", "\n".join(rows))
    with gzip.open(tmp_path / "SPY-1m.csv.gz", "wt") as text:
        text.write(f"time,open,high,low,close,volume\n{january},1,2,1,2,9\n")

    end = START + timedelta(days=1)
    btc = load_bars(tmp_path, "BTCUSDT", START, end)
    assert [b.close for b in btc] == [1, 2]
    assert btc[0].bucket_start == START
    assert [b.volume for b in load_bars(tmp_path, "SPY", START, end)] == [9]
    assert load_bars(tmp_path, "SPY", end, end + timedelta(days=1)) == []
    with pytest.raises(FileNotFoundError):
        load_bars(tmp_path, "QQQ", START, end)


def test_resample_and_merge() -> None:
    bars = [_bar(i, str(10 + i), str(11 + i)) for i in range(7)]
    first, second = resample(bars, 5)
    assert (first.open, first.high, first.low, first.close) == (10, 15, 10, 15)
    assert second.bucket_start == START + timedelta(minutes=5)

    pairs = merge([bars[:3], [_bar(i, "1", "1", "SPY") for i in range(3)]])
    assert [(b.symbol, n.bucket_start - b.bucket_start) for b, n in pairs] == [
        ("AAPL", timedelta(minutes=1)),
        ("SPY", timedelta(minutes=1)),
    ] * 2


def _trade(day: int, pnl: float, signal: float) -> Trade:
    when = START + timedelta(days=day)
    return Trade(
        strategy_id="s", symbol="AAPL", side=Side.BUY, entry_price=Decimal(100),
        entry_quantity=Decimal(1), entry_order_id=uuid4(), entry_time=when, exit_time=when,
        exit_order_id=uuid4(), exit_price=Decimal(100), realized_pnl=Decimal(str(pnl)),
        status=TradeStatus.CLOSED, features={"signal": signal},
    )


def test_statistics() -> None:
    stats = trade_stats([_trade(d, 1 if d % 2 else -0.5, 0) for d in range(40)])
    assert stats is not None
    assert (stats.count, stats.win_rate, stats.mean_bps) == (40, 0.5, 25)
    assert stats.low_bps < 25 < stats.high_bps
    assert trade_stats([]) is None
    assert max_drawdown([100, 120, 90, 130]) == 0.25


def test_model_check_tells_a_useful_feature_from_noise() -> None:
    rng = random.Random(1)

    def trades(useful: bool) -> list[Trade]:
        out = []
        for day in range(400):
            x = rng.random()
            wins = x > 0.5 if useful else rng.random() > 0.5
            out.append(_trade(day, 1 if wins else -1, x))
        return out

    good = trades(useful=True)
    check = check_model(good[:300], good[300:], min_samples=100, threshold=0.55)
    assert check.active
    assert check.auc is not None and check.auc > 0.95
    assert check.approved is not None and check.approved.mean_bps > 80
    noise = trades(useful=False)
    assert not check_model(noise[:300], noise[300:], min_samples=100, threshold=0.8).active


def test_alpaca_download_pages_and_keeps_the_regular_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def bar(ts: str) -> dict[str, Any]:
        return {"t": ts, "o": 1, "h": 2, "l": 1, "c": 2, "v": 5}

    pages = [
        {"bars": [bar("2026-01-05T14:29:00Z"), bar("2026-01-05T14:30:00Z")],
         "next_page_token": "two"},
        # New York is one hour closer to UTC in summer.
        {"bars": [bar("2026-07-06T13:30:00Z"), bar("2026-07-06T20:00:00Z")],
         "next_page_token": None},
    ]
    urls: list[str] = []

    def fake_urlopen(request: Any, timeout: int) -> io.BytesIO:
        urls.append(request.full_url)
        if len(urls) == 1:
            raise urllib.error.HTTPError(request.full_url, 429, "slow down", None, None)
        return io.BytesIO(json.dumps(pages.pop(0)).encode())

    monkeypatch.setenv("ALPACA_API_KEY", "k")
    monkeypatch.setenv("ALPACA_API_SECRET", "s")
    monkeypatch.setattr(download_alpaca_bars.time, "sleep", lambda _: None)
    monkeypatch.setattr(download_alpaca_bars.urllib.request, "urlopen", fake_urlopen)

    assert download_alpaca_bars.download("SPY", "2026-01-01", "2026-08-01", tmp_path) == 2
    assert "page_token=two" in urls[-1]
    year = datetime(2026, 1, 1, tzinfo=UTC), datetime(2027, 1, 1, tzinfo=UTC)
    loaded = load_bars(tmp_path, "SPY", *year)
    assert [b.bucket_start.isoformat() for b in loaded] == [
        "2026-01-05T14:30:00+00:00",
        "2026-07-06T13:30:00+00:00",
    ]


def test_gaussian_p_follows_the_sharpe_ratio() -> None:
    # Critical value of Chan's table 1.1: 2.326 leaves 1% above.
    daily = [0.0, 2.0] * 50
    mean_over_spread = float(np.mean(daily) / np.std(daily, ddof=1))
    shifted = [r - 1 + 2.326 / 10 / mean_over_spread for r in daily]
    assert gaussian_p(shifted) == pytest.approx(0.01, abs=0.0005)
    assert gaussian_p([0.0] * 10) == 1.0


def test_shuffled_bars_keep_the_returns_and_lose_the_order() -> None:
    real = [_walk(2000), _walk(2000, seed=4, symbol="SPY")]
    fake = shuffle_bars(real, seed=1)

    def moves(bars: list[Bar]) -> list[float]:
        return [round(float(b.close / a.close) - 1, 5) for a, b in pairwise(bars)]

    for before, after in zip(real, fake, strict=True):
        assert [b.bucket_end for b in after] == [b.bucket_end for b in before]
        assert moves(after) != moves(before)
        assert sorted(moves(after)) == pytest.approx(sorted(moves(before)), abs=2e-5)
        # Trades only between bars of the same time of day.
        assert any(moves(after)[59] == pytest.approx(m, abs=2e-5) for m in moves(before)[59::1440])
        assert check_bars(after) == []
    # Both symbols moved together: what happened in the same minute still does.
    joint, fake_joint = (sorted(np.add(moves(m[0]), moves(m[1]))) for m in (real, fake))
    assert np.allclose(joint, fake_joint, atol=5e-5)
    assert shuffle_bars(real, seed=1) == fake


def _real_trades(bars: list[Bar], starts: list[int], held: int) -> list[Trade]:
    return [
        _trade(0, 0, 0).model_copy(
            update={"entry_time": bars[s].bucket_end, "exit_time": bars[s + held].bucket_end}
        )
        for s in starts
    ]


def test_random_entries_spot_skill_and_its_absence() -> None:
    bars = _walk(3000)
    opens = [float(b.open) for b in bars]
    gains = sorted(range(2900), key=lambda i: opens[i + 21] / opens[i + 1], reverse=True)
    skilled = random_entries(
        _real_trades(bars, gains[:30], 20), [bars], simulations=500, seed=1
    )
    assert skilled.p_value == pytest.approx(1 / 501)
    average = random_entries(
        _real_trades(bars, list(range(0, 2900, 29)), 20), [bars], simulations=500, seed=1
    )
    assert 0.05 < average.p_value < 0.95
    both = skilled + average
    assert (both.count, both.observed) == (130, skilled.observed + average.observed)


def test_performance_figures() -> None:
    days = [date(2026, 1, 1) + timedelta(days=i) for i in range(365)]
    rng = random.Random(2)
    market = [rng.gauss(0, 0.01) for _ in days]
    half = performance(days, [r / 2 for r in market], market)
    assert half.sharpe == pytest.approx(performance(days, market, market).sharpe)
    assert half.information_ratio == pytest.approx(0, abs=1e-6)

    dip = [0.0] * 365
    dip[10], dip[100] = -0.5, 1.5
    result = performance(days, dip, market)
    assert result.total == pytest.approx(0.25)
    assert result.drawdown == pytest.approx(0.5)
    # From the last high until the new one, then flat at the new high.
    assert result.days_under_water == 90


def test_check_bars_finds_a_split_and_bad_prices() -> None:
    bars = _walk(300)
    assert check_bars(bars) == []
    split = bars + [_bar(300 + i, "50", "50") for i in range(5)]
    assert len(check_bars(split)) == 1
    assert "split" in check_bars(split)[0]
    broken = [*bars[:5], replace(bars[5], low=Decimal(0)), *bars[6:]]
    assert "imposibles" in check_bars(broken)[0]


def test_walk_forward_only_looks_back(tmp_path: Path) -> None:
    def period(result: float) -> PeriodResult:
        rng = random.Random(3)
        returns = [result + rng.gauss(0, 0.0001) for _ in range(30)]
        days = [date(2026, 1, 1) + timedelta(days=i) for i in range(30)]
        job = Job(tmp_path, ("AAPL",), START, START, 1, 0, allow_short=True)
        empty = ReplayResult()
        return PeriodResult(job, empty, empty, empty, days, returns, returns, luck={})

    variants = {
        5: [period(0.01), period(-0.01), period(-0.01)],
        60: [period(-0.01), period(0.03), period(0.02)],
    }
    chosen, result = _walk_forward(variants)
    assert chosen == [5, 60]  # the first pick is wrong, because it couldn't know
    assert result.total == pytest.approx(0.99**30 * 1.02**30 - 1, abs=0.01)


def test_only_the_chosen_strategies_run(tmp_path: Path) -> None:
    job = Job(tmp_path, ("AAPL", "TTWO"), START, START, 1, 0, allow_short=True)
    assert set(_prepare(job).strategies) == {"mean_reversion", "momentum"}
    alone = _prepare(replace(job, strategies=("mean_reversion",)))
    assert set(alone.strategies) == {"mean_reversion"}
    with pytest.raises(ValueError, match="unknown"):
        _prepare(replace(job, strategies=("typo",)))
