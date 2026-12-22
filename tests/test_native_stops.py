"""Stops resting at the exchange: engine, risk and Binance connector together."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from typing import Any

import pytest

from connectors.binance import BinanceConnector
from execution import ExecutionEngine
from feeds.aggregator import Bar
from models import Signal, SignalAction
from risk import RiskEngine
from risk.circuit_breaker import RiskCircuitBreaker
from strategies import build_enabled_strategies
from tests.fake_binance import FakeBinance
from tests.test_binance_connector import connect, crypto_settings
from tests.test_trade_recording import FakeRepo

LONG, EXIT = SignalAction.ENTER_LONG, SignalAction.EXIT_LONG


class CryptoBot:
    connector: BinanceConnector
    engine: ExecutionEngine

    def __init__(self, cfg: Any, exchange: FakeBinance, repo: FakeRepo | None = None) -> None:
        self.cfg, self.exchange, self.repo = cfg, exchange, repo or FakeRepo()

    async def start(self) -> CryptoBot:
        self.connector = await connect(self.cfg, self.exchange)
        self.risk = RiskEngine(
            self.cfg.risk, breaker=RiskCircuitBreaker(), quantity_decimals=8
        )
        self.engine = ExecutionEngine(
            connector=self.connector,
            risk_engine=self.risk,
            strategies=build_enabled_strategies(self.cfg),
            repo=self.repo,
            account_cache_ttl_seconds=0,
        )
        await self.engine.load_open_trades()
        await self.engine.resync_orders_on_startup()
        return self

    async def send(
        self, action: SignalAction, *, strategy: str = "momentum", stop: str | None = "98000"
    ) -> Any:
        price = self.exchange.prices["BTCUSDT"]
        return await self.engine.process_signal(
            Signal(
                strategy_id=strategy,
                symbol="BTCUSDT",
                action=action,
                confidence=0.8,
                target_price=price,
                stop_loss=D(stop) if stop else None,
            ),
            reference_price=price,
        )

    async def bar(self, price: str) -> None:
        self.exchange.set_price("BTCUSDT", price)
        start = datetime.now(tz=UTC)
        close = D(price)
        await self.engine.on_bar(
            Bar("BTCUSDT", close, close, close, close, 1, start, start + timedelta(minutes=1))
        )

    @property
    def resting(self) -> list[dict[str, Any]]:
        return [o for o in self.exchange.orders if o["status"] == "NEW"]


@pytest.fixture
async def bot(monkeypatch: pytest.MonkeyPatch) -> CryptoBot:
    return await CryptoBot(crypto_settings(monkeypatch), FakeBinance()).start()


async def test_entry_leaves_a_stop_and_its_fill_closes_the_trade(bot: CryptoBot) -> None:
    result = await bot.send(LONG)
    assert result.order.quantity == D("0.005")  # 5% of 10,000 USDT
    (stop,) = bot.resting
    assert (stop["type"], stop["stopPrice"], stop["origQty"]) == ("STOP_LOSS", "98000", "0.00499")

    bot.exchange.set_price("BTCUSDT", "97900")  # inside the minute, no bar yet
    assert bot.exchange.orders[-1]["status"] == "FILLED"
    await bot.engine.poll_pending_orders()
    (trade,) = bot.repo.closed
    assert trade.entry_quantity == D("0.00499")
    # Entry and exit fees are in the P&L.
    expected = D("0.00499") * (97900 * D("0.999") - 100000 / D("0.999"))
    assert trade.realized_pnl == pytest.approx(expected)
    assert bot.repo.positions == {}
    assert bot.risk.consecutive_losses == 1


async def test_strategy_exit_cancels_the_stop_first(bot: CryptoBot) -> None:
    await bot.send(LONG)
    bot.exchange.set_price("BTCUSDT", "101000")
    result = await bot.send(EXIT)
    assert result.submitted
    assert bot.resting == []
    assert len(bot.repo.closed) == 1
    assert await bot.repo.get_open_orders() == []
    assert (await bot.send(LONG)).submitted
    assert len(bot.resting) == 1


async def test_exit_after_the_stop_filled_does_not_sell_again(bot: CryptoBot) -> None:
    await bot.send(LONG)
    bot.exchange.set_price("BTCUSDT", "97000")
    result = await bot.send(EXIT)
    assert result.reason == "closed_by_native_stop"
    assert len(bot.repo.closed) == 1
    assert sum(o["side"] == "SELL" for o in bot.exchange.orders) == 1


async def test_bar_past_the_stop_after_it_filled(bot: CryptoBot) -> None:
    await bot.send(LONG)
    await bot.bar("97000")
    assert len(bot.repo.closed) == 1
    assert sum(o["side"] == "SELL" for o in bot.exchange.orders) == 1


async def test_two_strategies_have_a_stop_each(bot: CryptoBot) -> None:
    await bot.send(LONG, strategy="momentum", stop="98000")
    await bot.send(LONG, strategy="mean_reversion", stop="96000")
    assert len(bot.resting) == 2
    bot.exchange.set_price("BTCUSDT", "97000")
    await bot.engine.poll_pending_orders()
    assert [t.strategy_id for t in bot.repo.closed] == ["momentum"]
    assert (await bot.send(EXIT, strategy="mean_reversion")).submitted
    assert len(bot.repo.closed) == 2
    assert bot.repo.positions == {}


async def test_stop_that_fills_while_the_bot_is_down(bot: CryptoBot) -> None:
    await bot.send(LONG)
    bot.exchange.set_price("BTCUSDT", "97000")
    after = await CryptoBot(bot.cfg, bot.exchange, bot.repo).start()
    assert len(after.repo.closed) == 1
    assert (await after.send(LONG, stop="95000")).reason != "already_in_position"


async def test_restart_keeps_the_resting_stop(bot: CryptoBot) -> None:
    await bot.send(LONG)
    after = await CryptoBot(bot.cfg, bot.exchange, bot.repo).start()
    await after.bar("100000")
    assert len(after.resting) == 1
    assert (await after.send(EXIT)).submitted
    assert after.resting == []


async def test_missing_stop_is_placed_on_the_next_bar(bot: CryptoBot) -> None:
    await bot.send(LONG)
    stop = bot.resting[0]
    await bot.connector.cancel_order(f"BTCUSDT:{stop['orderId']}")  # by hand
    await bot.engine.poll_pending_orders()
    assert bot.resting == []
    await bot.bar("100000")
    assert len(bot.resting) == 1


async def test_stop_already_passed_is_sold_at_the_bar_close(bot: CryptoBot) -> None:
    await bot.send(LONG, stop="100000")  # rejected: it would trigger at once
    assert bot.resting == []
    await bot.bar("99900")
    assert len(bot.repo.closed) == 1


async def test_exit_waits_when_the_stop_cannot_be_cancelled(bot: CryptoBot) -> None:
    await bot.send(LONG)
    cancel = bot.connector.cancel_order

    async def refuse(_: str) -> bool:
        return False

    bot.connector.cancel_order = refuse  # type: ignore[method-assign]
    assert (await bot.send(EXIT)).reason == "native_stop_not_released"
    assert len(bot.resting) == 1
    bot.connector.cancel_order = cancel  # type: ignore[method-assign]
    assert (await bot.send(EXIT)).submitted


async def test_shorts_are_dropped(bot: CryptoBot) -> None:
    result = await bot.send(SignalAction.ENTER_SHORT)
    assert result.reason == "short_not_supported"
    assert bot.exchange.orders == []
