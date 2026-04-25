"""Self-learning module.

Two cooperating components live here:

1. :class:`RegimeDetector` — tags each symbol with a market regime
   (``TRENDING`` / ``RANGING`` / ``VOLATILE`` / ``UNKNOWN``).  Strategies
   consume the regime to dampen / boost signal confidence.  The detector
   uses an HMM when ``hmmlearn`` is importable; otherwise it falls back
   to a deterministic heuristic over ADX + ATR z-score.

2. :class:`MetaLearner` — a ``RandomForestClassifier`` wrapper that
   predicts the win probability of a candidate signal given its features
   vector.  Low-confidence signals can be vetoed by the execution engine.

3. :class:`LearningLoop` — the background retraining task.  Every
   ``settings.learning.retrain_interval_hours`` hours it pulls closed
   trades from Postgres, retrains each strategy's meta-learner on the
   majority of the data, validates on the held-out tail, and — if OOS
   accuracy clears ``oos_accuracy_threshold`` — persists a new
   ``model_versions`` row and swaps the active model atomically.

The loop is **failure-tolerant**: any exception is logged, counted, and
the previous (active) model stays in service.  This is how APEX keeps
learning without ever letting a broken model interrupt trading.
"""

from learning.loop import LearningLoop
from learning.meta_learner import MetaLearner, MetaLearnerRegistry, Prediction
from learning.regime import RegimeDetector

__all__ = [
    "LearningLoop",
    "MetaLearner",
    "MetaLearnerRegistry",
    "Prediction",
    "RegimeDetector",
]
