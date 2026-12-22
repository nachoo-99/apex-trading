"""Market-regime detection — configured thresholds, or an optional HMM.

The execution engine feeds every closed bar to :meth:`RegimeDetector.observe_bar`,
which keeps a short rolling window of ADX and ATR values per symbol.
Classification is done one of two ways:

* **Threshold path** (default) — applies ``learning.regime`` from the settings:

    * ``|atr_zscore| >= atr_volatile_z_threshold`` → ``VOLATILE``
    * ``ADX >= adx_trending_threshold`` → ``TRENDING``
    * ``ADX <= adx_ranging_threshold`` → ``RANGING``
    * otherwise → ``UNKNOWN``

* **HMM path** — only with ``use_hmm: true`` and ``hmmlearn`` installed. A
  3-state HMM is refit on the window at every bar. Its labels are relative to
  that window (the lowest-ADX state is always "ranging", even in a strong
  trend) and ignore the thresholds, so the two paths do not agree.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

import structlog

from models import MarketRegime
from strategies.features import FeatureWindow

if TYPE_CHECKING:
    from config.settings import LearningConfig
    from feeds.aggregator import Bar
    from strategies.features import FeatureValues

logger = structlog.get_logger(__name__)


_WINDOW = 120  # ~2 hours of 1-minute bars — enough for HMM convergence


@dataclass(slots=True)
class _SymbolWindow:
    adx: deque[float]
    atr: deque[float]
    last_regime: MarketRegime = MarketRegime.UNKNOWN

    @classmethod
    def fresh(cls) -> _SymbolWindow:
        return cls(
            adx=deque(maxlen=_WINDOW),
            atr=deque(maxlen=_WINDOW),
        )


class RegimeDetector:
    """Per-symbol market-regime tagger.

    The detector is passive — it exposes :meth:`observe` (called from the
    execution / feature pipeline) and :meth:`regime_for` (called from
    strategies and the execution engine before evaluating signals).
    """

    def __init__(self, cfg: LearningConfig) -> None:
        self._cfg = cfg
        self._state: dict[str, _SymbolWindow] = {}
        self._features = FeatureWindow()
        self._hmm_available = cfg.regime.use_hmm and _hmm_importable()
        if self._hmm_available:
            logger.info("learning.regime.hmm_enabled")
        else:
            logger.info("learning.regime.threshold_mode")

    # ---- observation ----------------------------------------------------

    def observe_bar(self, bar: Bar) -> MarketRegime:
        """Update the symbol's indicators with a closed bar and classify it."""
        return self.observe(bar.symbol, self._features.update(bar))

    def observe(self, symbol: str, values: FeatureValues) -> MarketRegime:
        if values.adx is None or values.atr is None:
            return self._state.get(symbol, _SymbolWindow.fresh()).last_regime
        win = self._state.setdefault(symbol, _SymbolWindow.fresh())
        win.adx.append(float(values.adx))
        win.atr.append(float(values.atr))
        regime = self._classify(win)
        win.last_regime = regime
        return regime

    def regime_for(self, symbol: str) -> MarketRegime:
        return self._state.get(symbol, _SymbolWindow.fresh()).last_regime

    # ---- classifier ----------------------------------------------------

    def _classify(self, win: _SymbolWindow) -> MarketRegime:
        if not win.adx:
            return MarketRegime.UNKNOWN
        adx_now = win.adx[-1]
        atr_z = _zscore(win.atr)
        if self._hmm_available and len(win.adx) >= 60:
            try:
                return self._classify_hmm(win)
            except Exception as exc:
                logger.warning("learning.regime.hmm_failed", error=str(exc))
        return self._classify_heuristic(adx_now, atr_z)

    def _classify_heuristic(self, adx: float, atr_z: float) -> MarketRegime:
        cfg = self._cfg.regime
        if abs(atr_z) >= float(cfg.atr_volatile_z_threshold):
            return MarketRegime.VOLATILE
        if adx >= float(cfg.adx_trending_threshold):
            return MarketRegime.TRENDING
        if adx <= float(cfg.adx_ranging_threshold):
            return MarketRegime.RANGING
        return MarketRegime.UNKNOWN

    def _classify_hmm(self, win: _SymbolWindow) -> MarketRegime:  # pragma: no cover
        import numpy as np  # type: ignore[import-not-found]
        from hmmlearn.hmm import GaussianHMM  # type: ignore[import-not-found]

        atr_mean = sum(win.atr) / len(win.atr)
        atr_std = _stdev(win.atr) or 1.0
        obs = np.array(
            [[adx, (atr - atr_mean) / atr_std] for adx, atr in zip(win.adx, win.atr, strict=False)]
        )
        hmm = GaussianHMM(n_components=3, covariance_type="full", n_iter=25)
        hmm.fit(obs)
        state = int(hmm.predict(obs[-1:])[0])
        # Map states to regimes by their mean ADX — highest ADX = trending,
        # lowest = ranging, middle = volatile.
        means = [(i, float(hmm.means_[i][0])) for i in range(hmm.n_components)]
        means.sort(key=lambda p: p[1])
        mapping = {
            means[0][0]: MarketRegime.RANGING,
            means[1][0]: MarketRegime.VOLATILE,
            means[2][0]: MarketRegime.TRENDING,
        }
        return mapping.get(state, MarketRegime.UNKNOWN)


def _hmm_importable() -> bool:
    try:
        import hmmlearn.hmm  # type: ignore[import-not-found]  # noqa: F401
        import numpy  # type: ignore[import-not-found]  # noqa: F401
    except Exception:
        return False
    return True


def _zscore(values: deque[float]) -> float:
    if len(values) < 2:
        return 0.0
    mu = sum(values) / len(values)
    sd = _stdev(values)
    if sd == 0:
        return 0.0
    return (values[-1] - mu) / sd


def _stdev(values: deque[float]) -> float:
    if len(values) < 2:
        return 0.0
    mu = sum(values) / len(values)
    var = sum((x - mu) ** 2 for x in values) / (len(values) - 1)
    return math.sqrt(var)


# Keep Decimal visible for type-checkers that inspect this file.
_ = Decimal
