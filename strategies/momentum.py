"""Momentum strategy — EMA crossover gated by ADX.

Entry rules (long-only by default, can be flipped to short via params):

* ``ema_fast`` crosses above ``ema_slow`` AND ``adx >= min_adx`` → ENTER_LONG.
* Holding and ``ema_fast`` crosses back below ``ema_slow`` → EXIT_LONG.

Stops / targets are expressed as ATR multiples so the risk engine can
compute position-specific stop-loss / take-profit prices.

Hard gate: in ``RANGING`` regimes the strategy opens nothing — momentum entries
in sideways markets produce whipsaws. Mean-reversion dominates instead. Exits
are never gated: a position must be closable in any regime.
"""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING, Any

from models import MarketRegime, Signal, SignalAction
from strategies.base import BaseStrategy, StrategyContext

if TYPE_CHECKING:
    from feeds.aggregator import Bar
    from strategies.features import FeatureValues, FeatureWindow


class MomentumStrategy(BaseStrategy):
    id = "momentum_v1"

    def __init__(
        self,
        context: StrategyContext,
        *,
        features: FeatureWindow | None = None,
        min_adx: Decimal = Decimal("20"),
        atr_stop_mult: Decimal = Decimal("2"),
        atr_tp_mult: Decimal = Decimal("3"),
    ) -> None:
        super().__init__(context, features=features)
        self._min_adx = min_adx
        self._atr_stop = atr_stop_mult
        self._atr_tp = atr_tp_mult
        # Last (fast, slow) EMA per symbol for crossover detection.
        self._last_diff: dict[str, Decimal | None] = {}

    def on_bar(
        self,
        bar: Bar,
        *,
        values: FeatureValues,
        regime: MarketRegime,
    ) -> list[Signal]:
        if values.ema_fast is None or values.ema_slow is None:
            return []

        diff = values.ema_fast - values.ema_slow
        prev = self._last_diff.get(bar.symbol)
        self._last_diff[bar.symbol] = diff
        if prev is None:
            return []  # need a previous tick to detect crossover

        signals: list[Signal] = []
        crossed_up = prev <= 0 and diff > 0
        crossed_dn = prev >= 0 and diff < 0

        adx = values.adx or Decimal("0")
        base_conf = _confidence_from_adx(adx, regime)

        # Hard regime gate, entries only: momentum whipsaws in ranging markets.
        can_enter = regime != MarketRegime.RANGING and adx >= self._min_adx
        if crossed_up and can_enter and self.state.is_flat(bar.symbol):
            signals.append(self._entry_long(bar, values, base_conf))
            # Optimistically mark state — will be corrected by fill feedback.
            self.state.set(bar.symbol, _side_long())
        elif crossed_dn and self.state.is_long(bar.symbol):
            signals.append(self._exit_long(bar, values, base_conf))
            self.state.set(bar.symbol, None)

        return signals

    # ------------------------------------------------------------------

    def _entry_long(
        self, bar: Bar, values: FeatureValues, confidence: float
    ) -> Signal:
        atr = values.atr or Decimal("0")
        stop = bar.close - (atr * self._atr_stop) if atr > 0 else None
        tp = bar.close + (atr * self._atr_tp) if atr > 0 else None
        return Signal(
            strategy_id=self.context.strategy_id,
            symbol=bar.symbol,
            action=SignalAction.ENTER_LONG,
            confidence=confidence,
            target_price=bar.close,
            stop_loss=stop if stop and stop > 0 else None,
            take_profit=tp if tp and tp > 0 else None,
            features=values.as_dict(),
        )

    def _exit_long(
        self, bar: Bar, values: FeatureValues, confidence: float
    ) -> Signal:
        return Signal(
            strategy_id=self.context.strategy_id,
            symbol=bar.symbol,
            action=SignalAction.EXIT_LONG,
            confidence=max(confidence, 0.6),
            target_price=bar.close,
            features=values.as_dict(),
        )


def _side_long() -> Any:
    # Late import keeps circular deps out of the hot path.
    from models import Side

    return Side.BUY


def _confidence_from_adx(adx: Decimal, regime: MarketRegime) -> float:
    """Map ADX [20, 50] → confidence [0.5, 0.9]; dampen in ranging markets."""
    clipped = max(min(float(adx), 50.0), 20.0)
    base = 0.5 + (clipped - 20.0) / 30.0 * 0.4
    if regime == MarketRegime.RANGING:
        base *= 0.6
    elif regime == MarketRegime.VOLATILE:
        base *= 0.8
    return round(base, 4)
