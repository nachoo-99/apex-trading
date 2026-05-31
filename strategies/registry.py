"""Strategy registry + factory.

Strategies are named in ``config.strategies`` (the ``dict[str, StrategyConfig]``
block). Only strategies with ``enabled: true`` are built. Params are
passed through via ``StrategyContext.params``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

import structlog

from strategies.base import BaseStrategy, StrategyContext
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


def _default_registry() -> StrategyRegistry:
    reg = StrategyRegistry()
    reg.register("momentum", MomentumStrategy)
    reg.register("mean_reversion", MeanReversionStrategy)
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
