"""Drive the real execution engine with past bars.

The strategies, the risk engine, the regime detector and the stops are the ones
the bot runs. Only these parts differ:

* **Time** is the close of the bar being replayed, so cooldowns last what they
  should.
* **Fills** happen at the open of the *next* bar, made worse by ``cost_bps``.
  A decision taken at a close never gets that same close.
* **The loss brake** has no operator to re-arm it. ``rearm`` says what happens
  instead: ``daily`` re-arms it at the first bar of the next UTC day, ``never``
  leaves the bot stopped, and ``off`` removes the brake to judge the signals.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from connectors.dry_run import DryRunConnector
from execution import ExecutionEngine
from learning import RegimeDetector
from models import Order, Side, Signal, SignalAction, Trade
from risk import RiskEngine
from risk.circuit_breaker import RiskCircuitBreaker
from strategies import build_enabled_strategies
from strategies.features import FeatureWindow

if TYPE_CHECKING:
    from collections.abc import Sequence

    from config import Settings
    from execution.engine import ExecutionResult
    from feeds.aggregator import Bar
    from strategies.features import FeatureValues

Rearm = Literal["daily", "never", "off"]

_BPS = Decimal("10000")
_EPOCH = datetime.fromtimestamp(0, tz=UTC)
_NO_LIMIT = 10**9


class Clock:
    def __init__(self) -> None:
        self.now = _EPOCH


class _Connector(DryRunConnector):
    def __init__(self, clock: Clock, cost_bps: Decimal, cash: Decimal) -> None:
        super().__init__(starting_cash=cash)
        self._clock = clock
        self._cost = cost_bps / _BPS

    def _fill_price(self, order: Order) -> Decimal:
        sign = 1 if order.side == Side.BUY else -1
        return super()._fill_price(order) * (1 + sign * self._cost)

    async def place_order(self, order: Order) -> Order:
        filled = await super().place_order(order)
        return filled.model_copy(
            update={"submitted_at": self._clock.now, "filled_at": self._clock.now}
        )


class _RiskEngine(RiskEngine):
    def __init__(self, clock: Clock, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._clock = clock

    def _now(self) -> datetime:
        return self._clock.now


class _ExecutionEngine(ExecutionEngine):
    def __init__(self, *, allow_short: bool, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._allow_short = allow_short

    async def process_signal(
        self, signal: Signal, *, reference_price: Decimal
    ) -> ExecutionResult:
        if signal.action == SignalAction.ENTER_SHORT and not self._allow_short:
            return self._drop(signal, "short_not_supported")
        return await super().process_signal(signal, reference_price=reference_price)


class SharedFeatures:
    """Indicator windows shared by bots that replay the same bars.

    Indicators depend only on the bars and the periods, so several bots with the
    same periods don't need to compute them again.
    """

    def __init__(self) -> None:
        self._windows: dict[tuple[Any, ...], _SharedWindow] = {}

    def like(self, window: FeatureWindow) -> _SharedWindow:
        key = tuple(
            getattr(window, name)
            for name in (
                "_ema_fast_period",
                "_ema_slow_period",
                "_rsi_period",
                "_atr_period",
                "_bb_period",
                "_bb_k",
                "_adx_period",
            )
        )
        return self._windows.setdefault(key, _SharedWindow(window))


class _SharedWindow(FeatureWindow):
    def __init__(self, window: FeatureWindow) -> None:
        super().__init__()
        self._window = window
        self._seen: dict[str, tuple[datetime, FeatureValues]] = {}

    def update(self, bar: Bar) -> FeatureValues:
        seen = self._seen.get(bar.symbol)
        if seen is not None and seen[0] == bar.bucket_start:
            return seen[1]
        values = self._window.update(bar)
        self._seen[bar.symbol] = (bar.bucket_start, values)
        return values


@dataclass
class ReplayResult:
    trades: list[Trade] = field(default_factory=list)
    equity: list[tuple[date, float]] = field(default_factory=list)  # last of each day
    trips: list[datetime] = field(default_factory=list)


class Replay:
    """One simulated bot. Feed it bars with :meth:`step`."""

    def __init__(
        self,
        settings: Settings,
        *,
        cost_bps: Decimal | float = 0,
        rearm: Rearm = "daily",
        allow_short: bool = True,
        cash: Decimal = Decimal("100000"),
        entry_filter: Any | None = None,
        shared: SharedFeatures | None = None,
    ) -> None:
        self.result = ReplayResult()
        self._clock = Clock()
        self._rearm = rearm
        self._breaker = RiskCircuitBreaker()
        self._breaker.on_trip(lambda _: self.result.trips.append(self._clock.now))
        risk = settings.risk
        if rearm == "off":
            rules = risk.rules.model_copy(
                update={"max_consecutive_losses": _NO_LIMIT, "max_drawdown_pct": Decimal(1)}
            )
            risk = risk.model_copy(update={"rules": rules})
        self._connector = _Connector(self._clock, Decimal(str(cost_bps)), cash)
        self._risk = _RiskEngine(self._clock, risk, breaker=self._breaker)
        record = self._risk.record_trade_result

        def record_trade(trade: Trade) -> None:
            self.result.trades.append(trade)
            record(trade)

        self._risk.record_trade_result = record_trade  # type: ignore[method-assign]
        strategies = build_enabled_strategies(settings)
        regime = RegimeDetector(settings.learning)
        if shared is not None:
            for strategy in strategies:
                strategy.features = shared.like(strategy.features)
            regime._features = shared.like(regime._features)
        self._engine = _ExecutionEngine(
            allow_short=allow_short,
            connector=self._connector,
            risk_engine=self._risk,
            strategies=strategies,
            regime_provider=regime,
            signal_filter=entry_filter,
            account_cache_ttl_seconds=0,
        )
        self._day: date | None = None

    async def step(self, bar: Bar, following: Bar) -> None:
        day = bar.bucket_end.date()
        if day != self._day:
            if self._day is not None:
                await self._close_day(self._day)
            self._day = day
            if self._rearm == "daily" and self._breaker.is_tripped:
                await self._breaker.reset(operator="backtest")
        self._clock.now = bar.bucket_end
        self._connector.set_reference_price(bar.symbol, following.open)
        await self._engine.on_bar(bar)

    async def finish(self) -> ReplayResult:
        if self._day is not None:
            await self._close_day(self._day)
        return self.result

    async def _close_day(self, day: date) -> None:
        self.result.equity.append((day, float((await self._connector.get_equity()).equity)))


async def replay(bars: Sequence[tuple[Bar, Bar]], bots: Sequence[Replay]) -> None:
    """Run several bots over the same bars."""
    for bar, following in bars:
        for bot in bots:
            await bot.step(bar, following)
    for bot in bots:
        await bot.finish()
