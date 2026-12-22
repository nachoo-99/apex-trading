"""Stop-loss enforcement on bar close."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from connectors import ConnectorError
from connectors.dry_run import DryRunConnector
from feeds.aggregator import Bar
from models import Order, OrderStatus, Side, Signal, SignalAction
from tests.test_trade_recording import Bot, LateFillConnector

LONG, SHORT = SignalAction.ENTER_LONG, SignalAction.ENTER_SHORT


async def _enter(
    bot: Bot, action: SignalAction, stop: str | None, strategy: str = "mean_reversion"
) -> None:
    bot.connector.set_reference_price("AAPL", Decimal("100"))
    result = await bot.engine.process_signal(
        Signal(
            strategy_id=strategy,
            symbol="AAPL",
            action=action,
            confidence=0.8,
            target_price=Decimal("100"),
            stop_loss=Decimal(stop) if stop else None,
        ),
        reference_price=Decimal("100"),
    )
    assert result.submitted
    await bot.engine.poll_pending_orders()


async def _bar(bot: Bot, close: str, *, low: str | None = None, high: str | None = None) -> None:
    price = Decimal(close)
    bot.connector.set_reference_price("AAPL", price)
    start = datetime.now(tz=UTC)
    await bot.engine.on_bar(
        Bar(
            symbol="AAPL",
            open=price,
            high=Decimal(high or close),
            low=Decimal(low or close),
            close=price,
            volume=1,
            bucket_start=start,
            bucket_end=start + timedelta(minutes=1),
        )
    )


@pytest.mark.parametrize(
    ("action", "stop", "safe", "hit", "pnl"),
    [(LONG, "98", "98.01", "97.5", "-125"), (SHORT, "102", "101.99", "102.5", "-125")],
)
async def test_stop_closes_trade_and_starts_cooldown(
    action: SignalAction, stop: str, safe: str, hit: str, pnl: str
) -> None:
    bot = Bot()
    await _enter(bot, action, stop)
    await _bar(bot, safe)
    assert bot.repo.closed == []

    await _bar(bot, hit)
    (trade,) = bot.repo.closed
    assert trade.realized_pnl == Decimal(pnl)
    assert bot.repo.positions == {}
    assert bot.side("mean_reversion") is None
    assert bot.risk.consecutive_losses == 1
    exit_order = next(o for o in bot.repo.orders.values() if o.id == trade.exit_order_id)
    assert bot.repo.signals[exit_order.signal_id].metadata["trigger"] == "stop_loss"


async def test_spike_inside_the_bar_does_not_sell() -> None:
    bot = Bot()
    await _enter(bot, LONG, "98")
    await _bar(bot, "100", low="50")
    assert bot.repo.closed == []


async def test_only_the_strategy_whose_stop_was_hit_is_closed() -> None:
    bot = Bot()
    await _enter(bot, LONG, "98", "mean_reversion")
    await _enter(bot, LONG, "95", "momentum")
    await _bar(bot, "97")
    assert [t.strategy_id for t in bot.repo.closed] == ["mean_reversion"]
    assert bot.repo.positions["AAPL"].quantity == Decimal("50")


async def test_unfilled_stop_order_is_not_sent_twice() -> None:
    bot = Bot(LateFillConnector(starting_cash=Decimal("100000")))
    await _enter(bot, LONG, "98")
    await _bar(bot, "97")
    await _bar(bot, "96")
    manual_exit = await bot.send(SignalAction.EXIT_LONG, "96", strategy="mean_reversion")
    assert manual_exit.reason == "exit_in_flight"
    assert len(bot.repo.orders) == 2

    await bot.engine.poll_pending_orders()
    assert len(bot.repo.closed) == 1
    assert bot.repo.positions == {}


async def test_exit_in_flight_survives_a_restart() -> None:
    class NeverFills(LateFillConnector):
        async def get_order_by_client_id(self, client_order_id: object) -> Order | None:
            order = self._orders.get(client_order_id)  # type: ignore[call-overload]
            if order is None or order.side == Side.BUY:
                return order
            return order.model_copy(
                update={"status": OrderStatus.SUBMITTED, "filled_quantity": Decimal("0")}
            )

        async def place_order(self, order: Order) -> Order:
            if order.side == Side.BUY:
                return await super().place_order(order)
            self._orders[order.client_order_id] = order
            return order.model_copy(update={"status": OrderStatus.SUBMITTED})

    connector = NeverFills(starting_cash=Decimal("100000"))
    before = Bot(connector)
    await _enter(before, LONG, "98")
    await _bar(before, "97")

    after = Bot(connector, before.repo)
    await after.engine.load_open_trades()
    await after.engine.resync_orders_on_startup()
    await _bar(after, "96")
    assert len(after.repo.orders) == 2


async def test_failed_stop_order_is_retried() -> None:
    class Flaky(DryRunConnector):
        down = False

        async def place_order(self, order: Order) -> Order:
            if self.down:
                raise ConnectorError("offline")
            return await super().place_order(order)

    connector = Flaky(starting_cash=Decimal("100000"))
    bot = Bot(connector)
    await _enter(bot, LONG, "98")
    connector.down = True
    await _bar(bot, "97")
    assert bot.repo.closed == []

    connector.down = False
    await bot.engine.poll_pending_orders()  # broker never got it → REJECTED
    await _bar(bot, "96")
    assert len(bot.repo.closed) == 1


async def test_stop_survives_restart() -> None:
    before = Bot()
    await _enter(before, LONG, "98")
    connector = DryRunConnector(starting_cash=Decimal("100000"))
    await connector.restore(await before.repo.get_simulated_fills())
    after = Bot(connector, before.repo)
    await after.engine.load_open_trades()
    await _bar(after, "97")
    assert len(after.repo.closed) == 1


async def test_stop_still_works_after_loss_streak_trip() -> None:
    bot = Bot()
    await _enter(bot, LONG, "98")
    for symbol in ("MSFT", "NVDA", "SPY", "QQQ"):
        await bot.send(LONG, "100", symbol=symbol)
        await bot.send(SignalAction.EXIT_LONG, "99", symbol=symbol)
    assert bot.breaker.is_tripped
    await _bar(bot, "97")
    assert bot.repo.positions == {}


async def test_trade_without_stop_is_left_open() -> None:
    bot = Bot()
    await _enter(bot, LONG, None)
    await _bar(bot, "50")
    assert bot.repo.closed == []
