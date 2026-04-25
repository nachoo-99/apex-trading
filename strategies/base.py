"""Strategy base class.

A strategy:

1. Is told what symbols it covers via :class:`StrategyContext`.
2. Receives bars one at a time through :meth:`on_bar`.
3. May emit zero, one, or several :class:`Signal` objects per bar.
4. Tracks its own "I already went long AAPL — don't double-enter" state in
   :class:`StrategyState`.

The execution engine is responsible for feeding bars, collecting emitted
signals, and gating them through the risk engine. Strategies never place
orders directly.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

import structlog

from config.settings import StrategyConfig
from feeds.aggregator import Bar
from models import MarketRegime, Side, Signal
from strategies.features import FeatureWindow

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Context & state
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class StrategyContext:
    strategy_id: str
    symbols: tuple[str, ...]
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class StrategyState:
    """In-memory per-symbol position tracking for the strategy's own book
    (separate from broker truth — this is "did I already send a long?")."""

    position_side: dict[str, Side | None] = field(default_factory=dict)

    def is_long(self, symbol: str) -> bool:
        return self.position_side.get(symbol) == Side.BUY

    def is_short(self, symbol: str) -> bool:
        return self.position_side.get(symbol) == Side.SELL

    def is_flat(self, symbol: str) -> bool:
        return self.position_side.get(symbol) is None

    def set(self, symbol: str, side: Side | None) -> None:
        self.position_side[symbol] = side


# ---------------------------------------------------------------------------
# Base strategy
# ---------------------------------------------------------------------------


class BaseStrategy(ABC):
    id: str  # subclasses set a stable id

    def __init__(
        self,
        context: StrategyContext,
        *,
        features: FeatureWindow | None = None,
    ) -> None:
        self._context = context
        self.state = StrategyState()
        self.features = features or FeatureWindow()
        self._log = logger.bind(strategy=context.strategy_id)

    @property
    def context(self) -> StrategyContext:
        return self._context

    @property
    def symbols(self) -> tuple[str, ...]:
        return self._context.symbols

    # -- lifecycle --------------------------------------------------------

    def on_start(self) -> None:  # pragma: no cover
        """Override to warm up state (e.g., preload bars)."""

    def on_stop(self) -> None:  # pragma: no cover
        """Override for clean shutdown."""

    # -- core -------------------------------------------------------------

    def handle(self, bar: Bar, regime: MarketRegime = MarketRegime.UNKNOWN) -> list[Signal]:
        """Update features and delegate to :meth:`on_bar`."""
        if bar.symbol not in self._context.symbols:
            return []
        values = self.features.update(bar)
        signals = self.on_bar(bar, values=values, regime=regime)
        for s in signals:
            self._log.info(
                "strategy.signal",
                symbol=s.symbol,
                action=s.action.value,
                confidence=s.confidence,
            )
        return signals

    @abstractmethod
    def on_bar(
        self,
        bar: Bar,
        *,
        values: Any,
        regime: MarketRegime,
    ) -> list[Signal]:
        """Return any signals produced by this bar."""

    # -- feedback ---------------------------------------------------------

    def acknowledge_fill(self, symbol: str, side: Side | None) -> None:
        """Called by the execution engine after a fill reconciles."""
        self.state.set(symbol, side)
