"""Background retrain loop — the self-improvement engine of APEX.

Every ``settings.learning.retrain_interval_hours`` hours the loop pulls
closed trades from Postgres, retrains each strategy's meta-learner and
activates the new model if OOS accuracy clears the threshold.

The loop is **never allowed to crash the process** — it catches any
exception, logs it, and schedules the next retrain.  If Postgres or
sklearn is unavailable, the existing active model continues to serve
predictions.
"""

from __future__ import annotations

import asyncio
from typing import Any, Protocol

import structlog

from config.settings import LearningConfig
from learning.meta_learner import MetaLearner, MetaLearnerRegistry, TrainingReport

logger = structlog.get_logger(__name__)


class _Repo(Protocol):
    async def closed_trades_for_learning(
        self, strategy_id: str, limit: int = ...
    ) -> list[dict[str, Any]]: ...

    async def insert_model_version(
        self,
        *,
        strategy_id: str,
        version: str,
        oos_accuracy: float | None,
        sample_count: int,
        hyperparameters: dict[str, Any],
        feature_importance: dict[str, float],
        artifact_path: str | None,
        activate: bool,
    ) -> None: ...


class LearningLoop:
    """Periodic retrain task.

    Not instantiated until Phase 2 wiring in ``main.py`` — the loop needs
    a live repository (Postgres) and the list of strategy IDs to train.
    """

    def __init__(
        self,
        *,
        cfg: LearningConfig,
        registry: MetaLearnerRegistry,
        repo: _Repo | None,
        strategy_ids: list[str],
        on_retrain: list[Any] | None = None,
    ) -> None:
        self._cfg = cfg
        self._registry = registry
        self._repo = repo
        self._strategy_ids = strategy_ids
        self._on_retrain = list(on_retrain or [])
        self._task: asyncio.Task[None] | None = None
        self._stopped = asyncio.Event()
        self._last_reports: dict[str, TrainingReport] = {}

    # ---- lifecycle ----------------------------------------------------

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopped.clear()
        self._task = asyncio.create_task(self._run(), name="learning.loop")
        logger.info(
            "learning.loop.started",
            interval_hours=self._cfg.retrain_interval_hours,
            strategies=self._strategy_ids,
        )

    async def stop(self) -> None:
        self._stopped.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    # ---- callbacks ----------------------------------------------------

    def add_listener(self, callback: Any) -> None:
        self._on_retrain.append(callback)

    def last_report(self, strategy_id: str) -> TrainingReport | None:
        return self._last_reports.get(strategy_id)

    # ---- internals ----------------------------------------------------

    async def _run(self) -> None:
        interval = max(60, int(self._cfg.retrain_interval_hours) * 3600)
        # First tick shortly after boot so we can publish a quick baseline
        # model on warm repositories.
        await asyncio.sleep(min(60, interval))
        while not self._stopped.is_set():
            try:
                await self.retrain_once()
            except Exception as exc:  # noqa: BLE001
                logger.error("learning.loop.tick_failed", error=str(exc))
            try:
                await asyncio.wait_for(self._stopped.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def retrain_once(self) -> dict[str, TrainingReport]:
        """Retrain every strategy once. Returns per-strategy reports."""
        reports: dict[str, TrainingReport] = {}
        for strategy_id in self._strategy_ids:
            learner = self._registry.ensure(
                strategy_id,
                min_samples=self._cfg.min_training_samples,
                holdout_pct=float(self._cfg.holdout_pct),
                accept_threshold=float(self._cfg.oos_accuracy_threshold),
                approve_threshold=float(self._cfg.oos_accuracy_threshold),
            )
            report = await self._retrain_strategy(learner)
            reports[strategy_id] = report
            self._last_reports[strategy_id] = report
            for cb in self._on_retrain:
                try:
                    cb(report)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "learning.loop.listener_failed",
                        error=str(exc),
                        strategy=strategy_id,
                    )
        return reports

    async def _retrain_strategy(self, learner: MetaLearner) -> TrainingReport:
        if self._repo is None:
            logger.info("learning.loop.no_repo", strategy=learner.strategy_id)
            return TrainingReport(
                strategy_id=learner.strategy_id,
                samples=0,
                accuracy=None,
                activated=False,
            )
        try:
            rows = await self._repo.closed_trades_for_learning(
                learner.strategy_id, limit=5000
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "learning.loop.fetch_failed",
                strategy=learner.strategy_id,
                error=str(exc),
            )
            return TrainingReport(
                strategy_id=learner.strategy_id,
                samples=0,
                accuracy=None,
                activated=False,
            )

        report = await asyncio.to_thread(learner.train, rows)

        if report.activated:
            try:
                await self._repo.insert_model_version(
                    strategy_id=report.strategy_id,
                    version=report.version,
                    oos_accuracy=report.accuracy,
                    sample_count=report.samples,
                    hyperparameters=report.hyperparameters,
                    feature_importance=report.feature_importance,
                    artifact_path=None,
                    activate=True,
                )
            except Exception as exc:  # noqa: BLE001
                logger.error(
                    "learning.loop.persist_failed",
                    strategy=learner.strategy_id,
                    error=str(exc),
                )
        return report
