"""Learning module — regime detector + meta-learner + news scorer."""

from __future__ import annotations

from decimal import Decimal

import pytest

from config.settings import LearningConfig, LearningRegimeConfig
from learning.meta_learner import MetaLearner
from learning.regime import RegimeDetector
from models import MarketRegime
from news.feed import score_headline
from strategies.features import FeatureValues


def _cfg() -> LearningConfig:
    return LearningConfig(
        retrain_interval_hours=6,
        min_training_samples=10,
        oos_accuracy_threshold=Decimal("0.55"),
        holdout_pct=Decimal("0.20"),
        regime=LearningRegimeConfig(
            adx_trending_threshold=Decimal("25"),
            adx_ranging_threshold=Decimal("20"),
            atr_volatile_z_threshold=Decimal("2.0"),
        ),
    )


def _values(adx: str, atr: str) -> FeatureValues:
    return FeatureValues(
        close=Decimal("100"),
        ema_fast=Decimal("100"),
        ema_slow=Decimal("100"),
        rsi=Decimal("50"),
        atr=Decimal(atr),
        bollinger_upper=None,
        bollinger_middle=None,
        bollinger_lower=None,
        adx=Decimal(adx),
        volatility=None,
    )


# ---------------------------------------------------------------------------
# Regime detector
# ---------------------------------------------------------------------------


def test_regime_detector_returns_trending_on_high_adx() -> None:
    det = RegimeDetector(_cfg())
    for _ in range(5):
        det.observe("AAPL", _values("30", "1.0"))
    assert det.regime_for("AAPL") == MarketRegime.TRENDING


def test_regime_detector_returns_ranging_on_low_adx() -> None:
    det = RegimeDetector(_cfg())
    for _ in range(5):
        det.observe("MSFT", _values("10", "1.0"))
    assert det.regime_for("MSFT") == MarketRegime.RANGING


def test_regime_detector_returns_volatile_on_atr_spike() -> None:
    det = RegimeDetector(_cfg())
    for _ in range(20):
        det.observe("SPY", _values("22", "1.0"))
    # Spike ATR dramatically — z-score will exceed the threshold.
    det.observe("SPY", _values("22", "10.0"))
    assert det.regime_for("SPY") == MarketRegime.VOLATILE


def test_regime_detector_missing_features_keeps_previous() -> None:
    det = RegimeDetector(_cfg())
    det.observe("AAPL", _values("30", "1.0"))
    before = det.regime_for("AAPL")
    # Observation with missing ADX should not flip the state.
    det.observe(
        "AAPL",
        FeatureValues(
            close=Decimal("100"), ema_fast=None, ema_slow=None,
            rsi=None, atr=None, bollinger_upper=None,
            bollinger_middle=None, bollinger_lower=None,
            adx=None, volatility=None,
        ),
    )
    assert det.regime_for("AAPL") == before


# ---------------------------------------------------------------------------
# Meta-learner
# ---------------------------------------------------------------------------


def test_meta_learner_neutral_before_training() -> None:
    learner = MetaLearner("momentum_v1")
    prediction = learner.predict({"ema_fast": 1.0, "ema_slow": 0.9})
    assert prediction.probability == pytest.approx(0.5)
    assert prediction.approved is True


def test_meta_learner_refuses_small_samples() -> None:
    learner = MetaLearner("momentum_v1", min_samples=50)
    rows = [
        {"features": {"x": 0.1, "y": 0.2}, "realized_pnl": 1.0}
        for _ in range(10)
    ]
    report = learner.train(rows)
    assert report.activated is False
    assert report.accuracy is None
    assert learner.is_active is False


def test_meta_learner_trains_when_sklearn_present() -> None:
    try:
        import numpy  # noqa: F401
        import sklearn  # noqa: F401
    except Exception:
        pytest.skip("sklearn/numpy not available")

    learner = MetaLearner(
        "momentum_v1",
        min_samples=40,
        holdout_pct=0.25,
        accept_threshold=0.0,
    )
    rows = []
    # y = 1 when x > 0 — trivially learnable.
    for i in range(80):
        x = (i % 40) - 20
        rows.append({"features": {"x": float(x), "noise": 0.0}, "realized_pnl": 1.0 if x > 0 else -1.0})
    report = learner.train(rows)
    assert report.accuracy is not None
    assert learner.is_active is True
    p_high = learner.predict({"x": 10.0}).probability
    p_low = learner.predict({"x": -10.0}).probability
    assert p_high > p_low


# ---------------------------------------------------------------------------
# News sentiment fallback
# ---------------------------------------------------------------------------


def test_positive_headline_scores_positive() -> None:
    score = score_headline("AAPL stock surges on record earnings beat")
    assert score.compound > 0
    assert score.positive > 0


def test_negative_headline_scores_negative() -> None:
    score = score_headline("Company stock plunges as fraud scandal emerges")
    assert score.compound < 0
    assert score.negative > 0


def test_neutral_headline_scores_zero() -> None:
    score = score_headline("Company announces product at event today")
    assert abs(score.compound) < 0.3
