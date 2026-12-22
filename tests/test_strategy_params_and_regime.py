"""Settings reach the strategies, and the regime detector sees every bar."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from config.settings import LearningConfig, LearningRegimeConfig, Settings, get_settings
from execution import ExecutionEngine
from feeds.aggregator import Bar
from learning.regime import RegimeDetector
from models import MarketRegime, Side, SignalAction
from strategies import build_enabled_strategies
from strategies.base import BaseStrategy, StrategyContext
from strategies.features import FeatureValues
from strategies.mean_reversion import MeanReversionStrategy
from strategies.momentum import MomentumStrategy

T0 = datetime(2026, 12, 21, 14, 30, tzinfo=UTC)


def _bar(i: int, close: float, symbol: str = "AAPL") -> Bar:
    c = Decimal(str(close))
    return Bar(
        symbol=symbol,
        open=c,
        high=c + Decimal("0.1"),
        low=c - Decimal("0.1"),
        close=c,
        volume=1,
        bucket_start=T0 + timedelta(minutes=i),
        bucket_end=T0 + timedelta(minutes=i + 1),
    )


def _values(**overrides: str) -> FeatureValues:
    base = {
        "close": "100", "ema_fast": "100", "ema_slow": "100", "rsi": "50", "atr": "1",
        "bollinger_upper": "102", "bollinger_middle": "100", "bollinger_lower": "98",
        "adx": "30", "volatility": "1",
    }
    return FeatureValues(**{k: Decimal(v) for k, v in (base | overrides).items()})


def _settings(**strategies: dict[str, Any]) -> Settings:
    return Settings(strategies={k: {"enabled": True, **v} for k, v in strategies.items()})


def _cross_up(strat: BaseStrategy, adx: str, regime: MarketRegime) -> list[SignalAction]:
    strat.on_bar(_bar(0, 100), values=_values(ema_fast="99"), regime=regime)
    signals = strat.on_bar(_bar(1, 100), values=_values(ema_fast="101", adx=adx), regime=regime)
    return [s.action for s in signals]


# -- strategy settings ------------------------------------------------------


@pytest.mark.parametrize(("adx", "enters"), [("22", False), ("24.9", False), ("25", True)])
def test_shipped_settings_require_adx_25(adx: str, enters: bool) -> None:
    get_settings.cache_clear()
    built = {s.context.strategy_id: s for s in build_enabled_strategies(get_settings())}
    actions = _cross_up(built["momentum"], adx, MarketRegime.UNKNOWN)
    assert (SignalAction.ENTER_LONG in actions) is enters


def test_mean_reversion_reads_its_settings() -> None:
    (strat,) = build_enabled_strategies(
        _settings(mean_reversion={"symbols": ["AAPL"], "rsi_oversold": 20, "rsi_period": 20})
    )
    at_band = _values(close="97", rsi="25")
    assert strat.on_bar(_bar(0, 97), values=at_band, regime=MarketRegime.UNKNOWN) == []

    readings = [strat.features.update(_bar(i, 100 + i % 3)).rsi for i in range(22)]
    assert readings[19] is None  # 20 changes need 21 bars
    assert readings[20] is not None


# -- regime detector --------------------------------------------------------


def test_thresholds_decide_unless_hmm_is_requested() -> None:
    assert LearningRegimeConfig().use_hmm is False
    det = RegimeDetector(LearningConfig())
    # Long enough for the HMM to take over. The lowest ADX of a strong trend
    # is still a trend.
    for i in range(80):
        det.observe("AAPL", _values(adx=str(40 + i % 20)))
    assert det.observe("AAPL", _values(adx="40")) == MarketRegime.TRENDING


async def test_engine_classifies_the_bar_before_the_strategies_see_it() -> None:
    seen: list[MarketRegime] = []

    class Probe(BaseStrategy):
        id = "probe"

        def on_bar(self, bar: Bar, *, values: Any, regime: MarketRegime) -> list[Any]:
            seen.append(regime)
            return []

    detector = RegimeDetector(LearningConfig())
    engine = ExecutionEngine(
        connector=object(),  # type: ignore[arg-type]
        risk_engine=object(),  # type: ignore[arg-type]
        strategies=[Probe(StrategyContext("probe", ("AAPL",)))],
        regime_provider=detector,
    )
    for i in range(15):
        await engine.on_bar(_bar(i, 100 + i))
    assert seen[13] == MarketRegime.UNKNOWN
    assert seen[14] == MarketRegime.TRENDING


# -- regime gates -----------------------------------------------------------


def test_momentum_gate_blocks_entries_but_not_exits() -> None:
    strat = MomentumStrategy(StrategyContext("momentum", ("AAPL",)))
    assert _cross_up(strat, "30", MarketRegime.RANGING) == []

    strat.state.set("AAPL", Side.BUY)
    signals = strat.on_bar(
        _bar(2, 100), values=_values(ema_fast="99", adx="10"), regime=MarketRegime.RANGING
    )
    assert [s.action for s in signals] == [SignalAction.EXIT_LONG]


def test_mean_reversion_gate_blocks_entries_but_not_exits() -> None:
    strat = MeanReversionStrategy(StrategyContext("mean_reversion", ("AAPL",)))
    at_band = _values(close="97", rsi="25")
    assert strat.on_bar(_bar(0, 97), values=at_band, regime=MarketRegime.TRENDING) == []

    strat.state.set("AAPL", Side.BUY)
    signals = strat.on_bar(_bar(1, 103), values=_values(), regime=MarketRegime.TRENDING)
    assert [s.action for s in signals] == [SignalAction.EXIT_LONG]
