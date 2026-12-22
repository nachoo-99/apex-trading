"""Numbers that say whether a strategy makes money, and how sure they are."""

from __future__ import annotations

import random
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from learning.meta_learner import MetaLearner

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import date

    from models import Trade

_RESAMPLES = 2000


def net_bps(trade: Trade) -> float:
    """Result of a closed trade in hundredths of a percent of the money put in."""
    return float(trade.realized_pnl or 0) / float(trade.entry_price * trade.entry_quantity) * 1e4


@dataclass(slots=True, frozen=True)
class TradeStats:
    count: int
    win_rate: float
    mean_bps: float
    low_bps: float  # 95% interval of the mean
    high_bps: float


def trade_stats(trades: Sequence[Trade]) -> TradeStats | None:
    if not trades:
        return None
    by_day: dict[date, list[float]] = defaultdict(list)
    for trade in trades:
        by_day[trade.entry_time.date()].append(net_bps(trade))
    values = [v for day in by_day.values() for v in day]
    low, high = _interval([(sum(day), len(day)) for day in by_day.values()])
    return TradeStats(
        count=len(values),
        win_rate=sum(bool(t.is_win) for t in trades) / len(values),
        mean_bps=sum(values) / len(values),
        low_bps=low,
        high_bps=high,
    )


def _interval(days: list[tuple[float, int]]) -> tuple[float, float]:
    """Bootstrap over whole days: trades of the same day are not independent."""
    rng = random.Random(7)
    means = []
    for _ in range(_RESAMPLES):
        sample = rng.choices(days, k=len(days))
        means.append(sum(s for s, _ in sample) / sum(n for _, n in sample))
    means.sort()
    return means[int(_RESAMPLES * 0.025)], means[int(_RESAMPLES * 0.975)]


def max_drawdown(equity: Sequence[float]) -> float:
    peak = worst = 0.0
    for value in equity:
        peak = max(peak, value)
        worst = max(worst, 1 - value / peak)
    return worst


@dataclass(slots=True, frozen=True)
class ModelCheck:
    """The learning model, trained on older trades and tried on newer ones."""

    trained_on: int
    active: bool  # passed the bot's own accuracy threshold
    accuracy: float | None  # what the bot would report
    always_lose_accuracy: float  # same trades, answering "loses" every time
    auc: float | None  # 0.5 = can't tell winners from losers
    everything: TradeStats | None
    approved: TradeStats | None


def check_model(
    older: Sequence[Trade], newer: Sequence[Trade], *, min_samples: int, threshold: float
) -> ModelCheck:
    older = sorted(older, key=lambda t: t.exit_time or t.entry_time)
    rows = [{"features": t.features, "realized_pnl": t.realized_pnl} for t in older]
    learner = MetaLearner(
        "backtest", min_samples=min_samples, accept_threshold=threshold, approve_threshold=threshold
    )
    report = learner.train(rows)
    holdout = older[int(len(older) * 0.8) :]
    losing = sum(not t.is_win for t in holdout) / len(holdout) if holdout else 0.0
    auc = None
    approved: list[Trade] = []
    if learner.is_active and newer:
        scores = [learner.predict(t.features) for t in newer]
        approved = [t for t, s in zip(newer, scores, strict=True) if s.approved]
        wins = [bool(t.is_win) for t in newer]
        if any(wins) and not all(wins):
            from sklearn.metrics import roc_auc_score  # noqa: PLC0415  (optional, slow)

            auc = float(roc_auc_score(wins, [s.probability for s in scores]))
    return ModelCheck(
        trained_on=len(older),
        active=learner.is_active,
        accuracy=report.accuracy,
        always_lose_accuracy=losing,
        auc=auc,
        everything=trade_stats(newer),
        approved=trade_stats(approved),
    )
