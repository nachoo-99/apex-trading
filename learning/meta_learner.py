"""Per-strategy meta-learner — predicts win probability of a signal.

The meta-learner is the "self-improvement" half of the learning loop.
It trains on *closed trades*: each row is the feature vector captured at
entry plus the realised P&L — positive P&L → label 1, else 0.

Design goals
------------

* **Optional dependency**: scikit-learn is imported lazily.  When it's
  missing the meta-learner is a thin shim that always returns ``0.5``
  (i.e. neutral), so the pipeline keeps running without ML.
* **Small-data safe**: if fewer than ``min_samples`` rows are available
  the learner refuses to fit and stays in the "neutral" state.
* **Deterministic**: a fixed ``random_state`` keeps OOS scoring
  reproducible across retrains.
* **Feature-agnostic**: feature names are discovered from training rows,
  so a strategy can add / remove indicators and the learner adapts on
  the next retrain.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


@dataclass(slots=True, frozen=True)
class Prediction:
    """Output of :meth:`MetaLearner.predict`.

    ``probability`` is in [0, 1]. ``approved`` is a convenience flag:
    the execution engine can treat low-probability signals as vetoed,
    though for Phase 2 it's advisory rather than enforced.
    """

    probability: float
    approved: bool
    reason: str = ""


@dataclass
class TrainingReport:
    strategy_id: str
    samples: int
    accuracy: float | None
    activated: bool
    feature_importance: dict[str, float] = field(default_factory=dict)
    version: str = ""
    hyperparameters: dict[str, Any] = field(default_factory=dict)


class MetaLearner:
    """RandomForest-backed signal classifier with graceful fallbacks."""

    def __init__(
        self,
        strategy_id: str,
        *,
        min_samples: int = 500,
        holdout_pct: float = 0.2,
        accept_threshold: float = 0.55,
        approve_threshold: float = 0.55,
        random_state: int = 42,
    ) -> None:
        self.strategy_id = strategy_id
        self._min_samples = min_samples
        self._holdout_pct = holdout_pct
        self._accept = accept_threshold
        self._approve = approve_threshold
        self._random_state = random_state
        self._model: Any | None = None
        self._features: list[str] = []
        self._version: str = ""
        self._accuracy: float | None = None

    # ------------------------------------------------------------------
    # Inference
    # ------------------------------------------------------------------

    @property
    def is_active(self) -> bool:
        return self._model is not None

    @property
    def version(self) -> str:
        return self._version

    @property
    def accuracy(self) -> float | None:
        return self._accuracy

    def predict(self, features: dict[str, float]) -> Prediction:
        if self._model is None:
            return Prediction(
                probability=0.5,
                approved=True,
                reason="model_unavailable_neutral",
            )
        row = [float(features.get(name, 0.0)) for name in self._features]
        try:
            proba = float(self._model.predict_proba([row])[0][1])
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "learning.meta.predict_failed",
                strategy=self.strategy_id,
                error=str(exc),
            )
            return Prediction(probability=0.5, approved=True, reason="predict_failed")
        return Prediction(
            probability=proba,
            approved=proba >= self._approve,
            reason="approved" if proba >= self._approve else "low_confidence",
        )

    # ------------------------------------------------------------------
    # Training
    # ------------------------------------------------------------------

    def train(self, rows: list[dict[str, Any]]) -> TrainingReport:
        """Fit on ``rows``. Each row must carry ``features`` (dict) and
        ``realized_pnl`` (float-like).

        Returns a :class:`TrainingReport` describing whether the new
        model was activated. The previous model stays in service on any
        error or if OOS accuracy is below the acceptance threshold.
        """
        samples = len(rows)
        if samples < self._min_samples:
            logger.info(
                "learning.meta.insufficient_samples",
                strategy=self.strategy_id,
                samples=samples,
                required=self._min_samples,
            )
            return TrainingReport(
                strategy_id=self.strategy_id,
                samples=samples,
                accuracy=None,
                activated=False,
            )

        try:
            import numpy as np  # type: ignore[import-not-found]
            from sklearn.ensemble import RandomForestClassifier  # type: ignore[import-not-found]
            from sklearn.metrics import accuracy_score  # type: ignore[import-not-found]
        except Exception as exc:  # noqa: BLE001
            logger.info(
                "learning.meta.sklearn_unavailable",
                strategy=self.strategy_id,
                error=str(exc),
            )
            return TrainingReport(
                strategy_id=self.strategy_id,
                samples=samples,
                accuracy=None,
                activated=False,
            )

        feature_names = _collect_feature_names(rows)
        if not feature_names:
            logger.warning("learning.meta.no_features", strategy=self.strategy_id)
            return TrainingReport(
                strategy_id=self.strategy_id,
                samples=samples,
                accuracy=None,
                activated=False,
            )

        X, y = _to_matrix(rows, feature_names)
        if sum(y) == 0 or sum(y) == len(y):
            # single-class target — classifier can't learn a boundary.
            logger.info(
                "learning.meta.single_class_target",
                strategy=self.strategy_id,
                positive=sum(y),
                total=len(y),
            )
            return TrainingReport(
                strategy_id=self.strategy_id,
                samples=samples,
                accuracy=None,
                activated=False,
            )

        split = max(1, int(len(X) * (1.0 - self._holdout_pct)))
        X_train, X_test = X[:split], X[split:]
        y_train, y_test = y[:split], y[split:]

        hyperparams = {
            "n_estimators": 120,
            "max_depth": 8,
            "min_samples_leaf": 8,
            "class_weight": "balanced",
            "random_state": self._random_state,
        }
        clf = RandomForestClassifier(**hyperparams)
        try:
            clf.fit(np.array(X_train), np.array(y_train))
            y_pred = clf.predict(np.array(X_test))
            accuracy = float(accuracy_score(y_test, y_pred))
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "learning.meta.train_failed",
                strategy=self.strategy_id,
                error=str(exc),
            )
            return TrainingReport(
                strategy_id=self.strategy_id,
                samples=samples,
                accuracy=None,
                activated=False,
            )

        importance = {
            name: float(score)
            for name, score in zip(feature_names, clf.feature_importances_.tolist())
        }

        version = _mint_version()
        activated = accuracy >= self._accept
        if activated:
            self._model = clf
            self._features = feature_names
            self._version = version
            self._accuracy = accuracy
            logger.info(
                "learning.meta.activated",
                strategy=self.strategy_id,
                version=version,
                accuracy=accuracy,
                samples=samples,
            )
        else:
            logger.info(
                "learning.meta.rejected",
                strategy=self.strategy_id,
                accuracy=accuracy,
                threshold=self._accept,
            )

        return TrainingReport(
            strategy_id=self.strategy_id,
            samples=samples,
            accuracy=accuracy,
            activated=activated,
            feature_importance=importance,
            version=version,
            hyperparameters=hyperparams,
        )


class MetaLearnerRegistry:
    """Collection of per-strategy learners indexed by ``strategy_id``."""

    def __init__(self) -> None:
        self._learners: dict[str, MetaLearner] = {}

    def get(self, strategy_id: str) -> MetaLearner:
        return self._learners.setdefault(strategy_id, MetaLearner(strategy_id))

    def ensure(self, strategy_id: str, **kwargs: Any) -> MetaLearner:
        if strategy_id not in self._learners:
            self._learners[strategy_id] = MetaLearner(strategy_id, **kwargs)
        return self._learners[strategy_id]

    def all(self) -> list[MetaLearner]:
        return list(self._learners.values())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _collect_feature_names(rows: list[dict[str, Any]]) -> list[str]:
    names: set[str] = set()
    for row in rows:
        raw = row.get("features") or {}
        if isinstance(raw, str):
            import json

            try:
                raw = json.loads(raw)
            except json.JSONDecodeError:
                continue
        if isinstance(raw, dict):
            for k, v in raw.items():
                if _is_floatable(v):
                    names.add(k)
    return sorted(names)


def _to_matrix(
    rows: list[dict[str, Any]], feature_names: list[str]
) -> tuple[list[list[float]], list[int]]:
    import json

    X: list[list[float]] = []
    y: list[int] = []
    for row in rows:
        raw = row.get("features") or {}
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except json.JSONDecodeError:
                raw = {}
        if not isinstance(raw, dict):
            raw = {}
        X.append([_coerce(raw.get(name, 0.0)) for name in feature_names])
        pnl = row.get("realized_pnl")
        y.append(1 if pnl is not None and float(pnl) > 0 else 0)
    return X, y


def _coerce(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _is_floatable(value: Any) -> bool:
    if isinstance(value, (int, float)):
        return not (isinstance(value, float) and math.isnan(value))
    try:
        float(value)
        return True
    except (TypeError, ValueError):
        return False


def _mint_version() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
