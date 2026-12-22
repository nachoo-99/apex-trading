"""Mean-reversion strategy — Bollinger touch + RSI confirmation.

Entry rules:

* Close below ``bollinger_lower`` AND ``rsi <= rsi_oversold`` → ENTER_LONG.
* Close above ``bollinger_upper`` AND ``rsi >= rsi_overbought`` → ENTER_SHORT.

Exit rules:

* Long held and close crosses back above ``bollinger_middle + atr*tp_mult`` → EXIT_LONG.
* Short held and close crosses back below ``bollinger_middle - atr*tp_mult`` → EXIT_SHORT.

Mean-reversion thrives in ranging markets. Hard gate: in TRENDING regimes the
strategy opens nothing — momentum dominates and mean-reversion generates false
signals. Exits are never gated: a position must be closable in any regime. The TP target is set beyond the Bollinger midline by 0.5×ATR to
improve the realized R:R from ~0.7:1 to ~1.1:1.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

from models import MarketRegime, Side, Signal, SignalAction
from strategies.base import BaseStrategy, StrategyContext

if TYPE_CHECKING:
    from feeds.aggregator import Bar
    from strategies.features import FeatureValues, FeatureWindow


class MeanReversionStrategy(BaseStrategy):
    id = "mean_reversion_v1"

    def __init__(
        self,
        context: StrategyContext,
        *,
        features: FeatureWindow | None = None,
        rsi_oversold: Decimal = Decimal("30"),
        rsi_overbought: Decimal = Decimal("70"),
        atr_stop_mult: Decimal = Decimal("1.5"),
        atr_tp_mult: Decimal = Decimal("0.5"),
    ) -> None:
        super().__init__(context, features=features)
        self._rsi_oversold = rsi_oversold
        self._rsi_overbought = rsi_overbought
        self._atr_stop = atr_stop_mult
        self._atr_tp = atr_tp_mult

    def on_bar(
        self,
        bar: Bar,
        *,
        values: FeatureValues,
        regime: MarketRegime,
    ) -> list[Signal]:
        if (
            values.bollinger_upper is None
            or values.bollinger_lower is None
            or values.bollinger_middle is None
            or values.rsi is None
        ):
            return []

        atr = values.atr or Decimal("0")
        tp_offset = atr * self._atr_tp if atr > 0 else Decimal("0")
        close = bar.close
        signals: list[Signal] = []
        conf = _confidence(regime)

        if self.state.is_flat(bar.symbol):
            # Hard regime gate, entries only: false signals in trending markets.
            if regime == MarketRegime.TRENDING:
                return []
            if close <= values.bollinger_lower and values.rsi <= self._rsi_oversold:
                signals.append(self._entry(bar, values, SignalAction.ENTER_LONG, conf, tp_offset))
                self.state.set(bar.symbol, Side.BUY)
            elif close >= values.bollinger_upper and values.rsi >= self._rsi_overbought:
                signals.append(self._entry(bar, values, SignalAction.ENTER_SHORT, conf, tp_offset))
                self.state.set(bar.symbol, Side.SELL)
        elif self.state.is_long(bar.symbol) and close >= values.bollinger_middle + tp_offset:
            signals.append(self._exit(bar, values, SignalAction.EXIT_LONG, conf))
            self.state.set(bar.symbol, None)
        elif self.state.is_short(bar.symbol) and close <= values.bollinger_middle - tp_offset:
            signals.append(self._exit(bar, values, SignalAction.EXIT_SHORT, conf))
            self.state.set(bar.symbol, None)

        return signals

    def _entry(
        self,
        bar: Bar,
        values: FeatureValues,
        action: SignalAction,
        confidence: float,
        tp_offset: Decimal = Decimal("0"),
    ) -> Signal:
        atr = values.atr or Decimal("0")
        if action == SignalAction.ENTER_LONG:
            stop = bar.close - atr * self._atr_stop if atr > 0 else None
            tp = values.bollinger_middle + tp_offset if values.bollinger_middle else None
        else:
            stop = bar.close + atr * self._atr_stop if atr > 0 else None
            tp = values.bollinger_middle - tp_offset if values.bollinger_middle else None
        return Signal(
            strategy_id=self.context.strategy_id,
            symbol=bar.symbol,
            action=action,
            confidence=confidence,
            target_price=bar.close,
            stop_loss=stop if stop and stop > 0 else None,
            take_profit=tp if tp and tp > 0 else None,
            features=values.as_dict(),
        )

    def _exit(
        self,
        bar: Bar,
        values: FeatureValues,
        action: SignalAction,
        confidence: float,
    ) -> Signal:
        return Signal(
            strategy_id=self.context.strategy_id,
            symbol=bar.symbol,
            action=action,
            confidence=max(confidence, 0.6),
            target_price=bar.close,
            features=values.as_dict(),
        )


def _confidence(regime: MarketRegime) -> float:
    if regime == MarketRegime.RANGING:
        return 0.8
    if regime == MarketRegime.TRENDING:
        return 0.4
    if regime == MarketRegime.VOLATILE:
        return 0.55
    return 0.65
