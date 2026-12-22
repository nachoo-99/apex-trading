"""Paper trading end to end: signal → simulated fill → stored trade → risk."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import UUID  # noqa: TC003

import pytest

from config import get_settings
from connectors.dry_run import DryRunConnector
from execution import ExecutionEngine
from models import (
    AccountSnapshot,
    Order,
    OrderStatus,
    Position,
    Side,
    Signal,
    SignalAction,
    Trade,
    TradeStatus,
)
from risk import PositionReconciler, RiskEngine
from risk.circuit_breaker import RiskCircuitBreaker, RiskTripReason
from strategies import build_enabled_strategies


class FakeRepo:
    def __init__(self) -> None:
        self.signals: dict[UUID, Signal] = {}
        self.orders: dict[UUID, Order] = {}
        self.trades: dict[UUID, Trade] = {}
        self.positions: dict[str, Position] = {}
        self.fail_fills = False

    async def insert_signal(self, signal: Signal) -> None:
        self.signals[signal.id] = signal

    async def get_signal(self, signal_id: UUID) -> Signal | None:
        return self.signals.get(signal_id)

    async def upsert_order(self, order: Order) -> None:
        self.orders[order.client_order_id] = order

    async def record_fill(self, order: Order, trades: list[Trade]) -> None:
        if self.fail_fills:
            raise RuntimeError("db down")
        await self.upsert_order(order)
        self.trades.update({t.id: t for t in trades})

    async def get_open_orders(self) -> list[Order]:
        return [o for o in self.orders.values() if not o.is_terminal()]

    async def get_simulated_fills(self) -> list[Order]:
        return [o for o in self.orders.values() if o.filled_quantity > 0]

    async def get_open_trades(self, *, simulated: bool) -> list[Trade]:
        return [t for t in self.trades.values() if t.status == TradeStatus.OPEN]

    async def get_open_positions(self) -> list[Position]:
        return list(self.positions.values())

    async def upsert_position(self, position: Position) -> None:
        self.positions[position.symbol] = position

    async def close_position(self, symbol: str) -> None:
        self.positions.pop(symbol, None)

    async def insert_risk_event(self, **_: Any) -> None: ...

    @property
    def closed(self) -> list[Trade]:
        return [t for t in self.trades.values() if t.status == TradeStatus.CLOSED]


class LateFillConnector(DryRunConnector):
    """Like Alpaca: the fill is only visible to the poller, not to place_order."""

    fill_ratio = Decimal("1")

    async def place_order(self, order: Order) -> Order:
        filled = await super().place_order(order)
        if self.fill_ratio != 1:
            self._orders[order.client_order_id] = filled.model_copy(
                update={
                    "status": OrderStatus.CANCELLED,
                    "filled_quantity": order.quantity * self.fill_ratio,
                }
            )
        return order.model_copy(update={"status": OrderStatus.SUBMITTED})


class Bot:
    def __init__(self, connector: DryRunConnector | None = None, repo: Any = None) -> None:
        settings = get_settings()
        self.connector = connector or DryRunConnector(starting_cash=Decimal("100000"))
        self.repo = repo or FakeRepo()
        self.breaker = RiskCircuitBreaker()
        self.risk = RiskEngine(settings.risk, breaker=self.breaker)
        self.strategies = {
            s.context.strategy_id: s for s in build_enabled_strategies(settings)
        }
        self.engine = ExecutionEngine(
            connector=self.connector,
            risk_engine=self.risk,
            strategies=list(self.strategies.values()),
            repo=self.repo,
            dry_run=True,
            account_cache_ttl_seconds=0,
        )

    async def send(
        self,
        action: SignalAction,
        price: str,
        *,
        symbol: str = "AAPL",
        strategy: str = "momentum",
    ) -> Any:
        self.connector.set_reference_price(symbol, Decimal(price))
        return await self.engine.process_signal(
            Signal(
                strategy_id=strategy,
                symbol=symbol,
                action=action,
                confidence=0.8,
                target_price=Decimal(price),
                features={"rsi": 25.0},
            ),
            reference_price=Decimal(price),
        )

    def side(self, strategy: str = "momentum", symbol: str = "AAPL") -> Side | None:
        return self.strategies[strategy].state.position_side.get(symbol)


ENTER, EXIT = SignalAction.ENTER_LONG, SignalAction.EXIT_LONG


@pytest.mark.parametrize("connector_cls", [DryRunConnector, LateFillConnector])
async def test_enter_exit_records_trade_and_allows_reentry(connector_cls: Any) -> None:
    bot = Bot(connector_cls(starting_cash=Decimal("100000")))

    await bot.send(ENTER, "100")
    await bot.engine.poll_pending_orders()
    assert bot.side() == Side.BUY
    assert bot.side("mean_reversion") is None  # not its position
    assert bot.repo.positions["AAPL"].quantity == Decimal("50")

    await bot.send(EXIT, "110")
    await bot.engine.poll_pending_orders()
    (trade,) = bot.repo.closed
    assert trade.strategy_id == "momentum"
    assert (trade.entry_price, trade.exit_price) == (Decimal("100"), Decimal("110"))
    assert trade.realized_pnl == Decimal("500")
    assert trade.features == {"rsi": 25.0}
    assert bot.repo.positions == {}
    assert bot.side() is None
    assert {o.status for o in bot.repo.orders.values()} == {OrderStatus.FILLED}

    assert (await bot.send(ENTER, "110")).submitted
    await bot.engine.poll_pending_orders()
    assert bot.side() == Side.BUY


async def test_short_round_trip_pnl() -> None:
    bot = Bot()
    await bot.send(SignalAction.ENTER_SHORT, "100", strategy="mean_reversion")
    await bot.send(SignalAction.EXIT_SHORT, "90", strategy="mean_reversion")
    (trade,) = bot.repo.closed
    assert trade.side == Side.SELL
    assert trade.realized_pnl == Decimal("500")


async def test_each_strategy_only_closes_its_own_part() -> None:
    bot = Bot()
    await bot.send(ENTER, "100", strategy="momentum")
    await bot.send(ENTER, "100", strategy="mean_reversion")
    await bot.send(EXIT, "105", strategy="momentum")

    assert [t.strategy_id for t in bot.repo.closed] == ["momentum"]
    assert bot.repo.positions["AAPL"].quantity == Decimal("50")
    assert bot.side("mean_reversion") == Side.BUY


async def test_exit_without_own_trade_leaves_other_strategy_alone() -> None:
    bot = Bot()
    await bot.send(ENTER, "100", strategy="mean_reversion")
    result = await bot.send(EXIT, "105", strategy="momentum")
    assert result.reason == "nothing_to_exit"
    assert bot.repo.positions["AAPL"].quantity == Decimal("50")


async def test_partial_exit_splits_the_trade() -> None:
    connector = LateFillConnector(starting_cash=Decimal("100000"))
    bot = Bot(connector)
    await bot.send(ENTER, "100")
    await bot.engine.poll_pending_orders()
    connector.fill_ratio = Decimal("0.4")
    await bot.send(EXIT, "110")
    await bot.engine.poll_pending_orders()

    (closed,) = bot.repo.closed
    (still_open,) = await bot.repo.get_open_trades(simulated=True)
    assert closed.realized_pnl == Decimal("200")
    assert still_open.entry_quantity == Decimal("30")
    assert bot.side() == Side.BUY


async def test_failed_write_is_retried_and_counted_once() -> None:
    bot = Bot()
    await bot.send(ENTER, "100")
    bot.repo.fail_fills = True
    await bot.send(EXIT, "90")
    assert bot.repo.closed == []
    assert bot.risk.consecutive_losses == 0

    bot.repo.fail_fills = False
    await bot.engine.poll_pending_orders()
    await bot.engine.poll_pending_orders()
    assert len(bot.repo.closed) == 1
    assert bot.risk.consecutive_losses == 1


async def test_restart_keeps_simulated_book_and_open_trade() -> None:
    before = Bot()
    await before.send(ENTER, "100", symbol="MSFT")
    await before.send(EXIT, "110", symbol="MSFT")
    await before.send(ENTER, "100")
    account = await before.connector.get_equity()

    connector = DryRunConnector(starting_cash=Decimal("100000"))
    await connector.restore(await before.repo.get_simulated_fills())
    after = Bot(connector, before.repo)
    await PositionReconciler(connector, ledger=after.repo, breaker=after.breaker).sync_on_startup()
    await after.engine.load_open_trades()
    await after.engine.resync_orders_on_startup()
    await after.engine.seed_strategy_state_from_broker()

    restored: AccountSnapshot = await connector.get_equity()
    assert (restored.cash, restored.equity) == (account.cash, account.equity)
    assert after.side() == Side.BUY
    assert after.side("mean_reversion") is None
    await after.send(EXIT, "120")
    assert len(after.repo.closed) == 2
    assert after.repo.positions == {}


async def test_loss_starts_cooldown_on_that_symbol() -> None:
    bot = Bot()
    await bot.send(ENTER, "100")
    await bot.send(EXIT, "90")
    result = await bot.send(ENTER, "90")
    assert result.rejections[0].rule == "cooldown_after_loss_minutes"
    assert (await bot.send(ENTER, "100", symbol="MSFT")).submitted


async def test_loss_streak_blocks_entries_but_not_exits() -> None:
    bot = Bot()
    await bot.send(ENTER, "100", symbol="SPY")
    for symbol in ("AAPL", "MSFT", "NVDA", "QQQ"):
        await bot.send(ENTER, "100", symbol=symbol)
        await bot.send(EXIT, "99", symbol=symbol)
    assert bot.breaker.is_tripped
    assert bot.breaker.last_event is not None
    assert bot.breaker.last_event.reason == RiskTripReason.CONSECUTIVE_LOSSES

    assert (await bot.send(ENTER, "100", symbol="TTWO")).rejected
    assert (await bot.send(EXIT, "101", symbol="SPY")).submitted
    assert bot.repo.positions == {}

    # After a manual reset a single loss must not trip it again.
    await bot.breaker.reset(operator="test")
    await bot.send(ENTER, "100", symbol="SPY")
    await bot.send(EXIT, "99", symbol="SPY")
    assert bot.breaker.is_armed
    assert bot.risk.consecutive_losses == 1


async def test_panic_trip_blocks_exits_and_keeps_strategy_in_position() -> None:
    bot = Bot()
    await bot.send(ENTER, "100")
    bot.breaker.trip_nowait(RiskTripReason.PANIC, "test")
    assert (await bot.send(EXIT, "100")).rejected
    assert bot.side() == Side.BUY  # so the exit is attempted again


async def test_exit_goes_through_on_drawdown() -> None:
    bot = Bot()
    await bot.send(ENTER, "100")
    bot.connector._high_water_mark = Decimal("200000")
    assert (await bot.send(EXIT, "100")).submitted
    assert bot.breaker.is_tripped


async def test_open_trade_closed_outside_the_bot_is_not_resumed() -> None:
    bot = Bot()
    await bot.send(ENTER, "100")
    restarted = Bot(DryRunConnector(starting_cash=Decimal("100000")), bot.repo)
    assert await restarted.engine.load_open_trades() == 0


async def test_reconciler_without_ledger_does_not_trip() -> None:
    bot = Bot()
    await bot.send(ENTER, "100")
    await PositionReconciler(bot.connector, ledger=None, breaker=bot.breaker)._tick()
    assert bot.breaker.is_armed
