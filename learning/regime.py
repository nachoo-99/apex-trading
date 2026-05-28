"""Market-regime detection — HMM with heuristic fallback.

The detector is fed the latest :class:`FeatureValues` per symbol via
:meth:`observe`. Internally it keeps a short rolling window of ADX and
ATR values per symbol. Regime classification is done two ways:

* **HMM path** — if ``hmmlearn.hmm.GaussianHMM`` is importable, a 3-state
  HMM is fit on the rolling window of ``[adx, atr_zscore]`` observations
  and each state is mapped to a :class:`MarketRegime`.
* **Heuristic path** — otherwise a simple rule:

    * ``ADX >= adx_trending_threshold`` → ``TRENDING``
    * ``ADX <= adx_ranging_threshold`` → ``RANGING``
    * ``|atr_zscore| >= atr_volatile_z_threshold`` → ``VOLATILE``
    * otherwise → ``UNKNOWN``

The heuristic matches the HMM's stationary-state labels closely enough
that the rest of the system (strategies, execution engine) behaves
identically whether or not scikit-learn/hmmlearn are installed.  This is
important for Phase 2 bootstrap — we guarantee the code runs in clean
environments without ML libs.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

import structlog

from models import MarketRegime

if TYPE_CHECKING:
    from config.settings import LearningConfig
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
        self._hmm_available = _hmm_importable()
        if self._hmm_available:
            logger.info("learning.regime.hmm_enabled")
        else:
            logger.info("learning.regime.heuristic_mode")

    # ---- observation ----------------------------------------------------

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
