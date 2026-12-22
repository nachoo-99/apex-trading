"""Strategy registry + factory.

Strategies are named in ``config.strategies`` (the ``dict[str, StrategyConfig]``
block). Only strategies with ``enabled: true`` are built. The remaining keys of
the block travel in ``StrategyContext.params`` and are applied here; a key that
no strategy reads is logged, so a setting can't be ignored in silence.
"""

from __future__ import annotations

from collections.abc import Callable
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import structlog

from strategies.base import BaseStrategy, StrategyContext
from strategies.features import FeatureWindow
from strategies.mean_reversion import MeanReversionStrategy
from strategies.momentum import MomentumStrategy

if TYPE_CHECKING:
    from config import Settings

logger = structlog.get_logger(__name__)


Factory = Callable[[StrategyContext], BaseStrategy]


class StrategyRegistry:
    def __init__(self) -> None:
        self._factories: dict[str, Factory] = {}

    def register(self, name: str, factory: Factory) -> None:
        self._factories[name] = factory

    def build(self, name: str, context: StrategyContext) -> BaseStrategy:
        if name not in self._factories:
            raise KeyError(f"unknown strategy {name!r}")
        return self._factories[name](context)

    @property
    def registered(self) -> list[str]:
        return sorted(self._factories.keys())


def _decimal(value: Any) -> Decimal:
    return Decimal(str(value))  # via str: Decimal(2.1) would keep float noise


# YAML key → (constructor argument, converter)
_ParamMap = dict[str, tuple[str, Callable[[Any], Any]]]

_MOMENTUM_WINDOW: _ParamMap = {
    "ema_fast": ("ema_fast_period", int),
    "ema_slow": ("ema_slow_period", int),
}
_MOMENTUM_RULES: _ParamMap = {
    "min_adx": ("min_adx", _decimal),
    "atr_stop_mult": ("atr_stop_mult", _decimal),
    "atr_tp_mult": ("atr_tp_mult", _decimal),
}
_MEAN_REVERSION_WINDOW: _ParamMap = {
    "rsi_period": ("rsi_period", int),
    "bb_period": ("bollinger_period", int),
    "bb_std": ("bollinger_k", _decimal),
}
_MEAN_REVERSION_RULES: _ParamMap = {
    "rsi_oversold": ("rsi_oversold", _decimal),
    "rsi_overbought": ("rsi_overbought", _decimal),
    "atr_stop_mult": ("atr_stop_mult", _decimal),
    "atr_tp_mult": ("atr_tp_mult", _decimal),
}


def _from_params(
    cls: Callable[..., BaseStrategy], window: _ParamMap, rules: _ParamMap
) -> Factory:
    def pick(params: dict[str, Any], names: _ParamMap) -> dict[str, Any]:
        return {arg: conv(params[key]) for key, (arg, conv) in names.items() if key in params}

    def build(context: StrategyContext) -> BaseStrategy:
        params = context.params
        ignored = sorted(params.keys() - window.keys() - rules.keys())
        if ignored:
            logger.warning(
                "strategy.unknown_params", strategy=context.strategy_id, params=ignored
            )
        return cls(
            context, features=FeatureWindow(**pick(params, window)), **pick(params, rules)
        )

    return build


def _default_registry() -> StrategyRegistry:
    reg = StrategyRegistry()
    reg.register(
        "momentum", _from_params(MomentumStrategy, _MOMENTUM_WINDOW, _MOMENTUM_RULES)
    )
    reg.register(
        "mean_reversion",
        _from_params(MeanReversionStrategy, _MEAN_REVERSION_WINDOW, _MEAN_REVERSION_RULES),
    )
    return reg


def build_enabled_strategies(
    settings: Settings,
    *,
    registry: StrategyRegistry | None = None,
) -> list[BaseStrategy]:
    reg = registry or _default_registry()
    default_symbols = tuple(settings.data_feeds.symbols)
    built: list[BaseStrategy] = []
    for name, cfg in settings.strategies.items():
        if not cfg.enabled:
            continue
        extras = cfg.model_dump(exclude={"enabled"})
        symbols = tuple(extras.pop("symbols", default_symbols))
        ctx = StrategyContext(strategy_id=name, symbols=symbols, params=extras)
        try:
            built.append(reg.build(name, ctx))
        except KeyError:
            logger.warning("strategy.unknown_skipping", name=name)
    return built
