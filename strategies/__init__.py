"""Trading strategies.

Every strategy is a subclass of :class:`BaseStrategy` that consumes OHLCV
bars and emits :class:`Signal` objects. The learning module can veto or
re-weight signals before they hit the risk engine — that wiring lives in
:mod:`execution.engine`.

Available strategies
--------------------
* :class:`MomentumStrategy` — EMA crossover gated by ADX (trend filter).
* :class:`MeanReversionStrategy` — Bollinger band touch with RSI confirmation.
"""

from strategies.base import BaseStrategy, StrategyContext, StrategyState
from strategies.features import FeatureWindow, FeatureValues
from strategies.mean_reversion import MeanReversionStrategy
from strategies.momentum import MomentumStrategy
from strategies.registry import StrategyRegistry, build_enabled_strategies

__all__ = [
    "BaseStrategy",
    "FeatureValues",
    "FeatureWindow",
    "MeanReversionStrategy",
    "MomentumStrategy",
    "StrategyContext",
    "StrategyRegistry",
    "StrategyState",
    "build_enabled_strategies",
]
