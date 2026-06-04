"""Real-time performance analytics — Sharpe, win rate, R:R, expected value.

Runs as a background task, querying closed trades from Postgres every
``interval_seconds`` and publishing results to Prometheus. This is the
source of truth for the "Camino al Sistema Excepcional" Grafana row.

Sharpe interpretation (annualized):
  < 0.5  → noisy / insufficient edge
  0.5–1.0 → system works but unpredictable months
  1.0–1.5 → solid — hedge funds charge 2-and-20 for this
  > 1.5  → exceptional — go-live candidate

Capital formula (from any Sharpe tier):
  capital_needed = monthly_income_target / (monthly_return_pct / 100)
"""

from __future__ import annotations

import asyncio
import math
import statistics
from collections import defaultdict
from typing import TYPE_CHECKING, Any

import structlog

from monitoring.metrics import metrics

if TYPE_CHECKING:
    from learning.regime import RegimeDetector

logger = structlog.get_logger(__name__)

_REGIME_NUMERIC = {"unknown": 0, "ranging": 1, "trending": 2, "volatile": 3}


class PerformanceTracker:
    """Background task that computes and publishes performance metrics."""

    def __init__(
        self,
        *,
        repo: Any,
        regime_detector: RegimeDetector,
        strategy_ids: list[str],
        interval_seconds: int = 300,
    ) -> None:
        self._repo = repo
        self._regime_detector = regime_detector
        self._strategy_ids = strategy_ids
        self._interval = interval_seconds
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._task is not None:
            return
        self._task = asyncio.create_task(self._run(), name="performance.tracker")
        logger.info(
            "performance.tracker.started",
            strategies=self._strategy_ids,
            interval_seconds=self._interval,
        )

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    def update_regime(self, symbol: str) -> None:
        """Update the market_regime gauge for a symbol. Called after each bar."""
        regime = self._regime_detector.regime_for(symbol)
        metrics.market_regime.labels(symbol=symbol).set(
            _REGIME_NUMERIC.get(regime.value, 0)
        )

    async def _run(self) -> None:
        await asyncio.sleep(60)  # first tick 1 min after boot
        while True:
            try:
                await self._tick()
            except Exception as exc:
                logger.warning("performance.tracker.tick_failed", error=str(exc))
            await asyncio.sleep(self._interval)

    async def _tick(self) -> None:
        if self._repo is None:
            return
        for strategy_id in self._strategy_ids:
            await self._update_strategy(strategy_id)

    async def _update_strategy(self, strategy_id: str) -> None:
        try:
            rows = await self._repo.closed_trades_for_learning(strategy_id, limit=2000)
        except Exception as exc:
            logger.warning(
                "performance.tracker.fetch_failed",
                strategy=strategy_id,
                error=str(exc),
            )
            return

        if not rows:
            return

        pnls = [float(r["realized_pnl"]) for r in rows if r.get("realized_pnl") is not None]
        if not pnls:
            return

        total = len(pnls)
        profits = [p for p in pnls if p > 0]
        losses = [abs(p) for p in pnls if p < 0]

        win_rate = len(profits) / total if total > 0 else 0.0
        avg_win = statistics.mean(profits) if profits else 0.0
        avg_loss = statistics.mean(losses) if losses else 0.0
        rr_ratio = avg_win / avg_loss if avg_loss > 0 else 0.0
        expected_value = win_rate * avg_win - (1 - win_rate) * avg_loss
        sharpe = _compute_sharpe(rows)

        metrics.sharpe_ratio.labels(strategy=strategy_id).set(sharpe)
        metrics.win_rate_pct.labels(strategy=strategy_id).set(win_rate)
        metrics.rr_ratio.labels(strategy=strategy_id).set(rr_ratio)
        metrics.expected_value_usd.labels(strategy=strategy_id).set(expected_value)
        metrics.trades_closed.labels(strategy=strategy_id).set(total)

        logger.info(
            "performance.updated",
            strategy=strategy_id,
            trades=total,
            win_rate=f"{win_rate:.1%}",
            rr=f"{rr_ratio:.2f}:1",
            sharpe=f"{sharpe:.3f}",
            ev_usd=f"${expected_value:.2f}",
        )


def _compute_sharpe(rows: list[dict[str, Any]]) -> float:
    """Annualized Sharpe from per-trade P&L aggregated by calendar day.

    Groups realized_pnl by exit_time date. Needs >= 5 trading days of
    data for a meaningful result — returns 0.0 otherwise.
    """
    daily: defaultdict[str, float] = defaultdict(float)
    for r in rows:
        exit_time = r.get("exit_time")
        pnl = r.get("realized_pnl")
        if exit_time is None or pnl is None:
            continue
        day = str(exit_time)[:10]
        daily[day] += float(pnl)

    pnls = list(daily.values())
    if len(pnls) < 5:
        return 0.0

    mean = sum(pnls) / len(pnls)
    if len(pnls) < 2:
        return 0.0
    std = statistics.stdev(pnls)
    if std == 0:
        return 0.0

    return (mean / std) * math.sqrt(252)
