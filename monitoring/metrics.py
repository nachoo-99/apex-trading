"""Prometheus metrics exporter.

We expose a small, focused set of metrics that match the runbook's
observability requirements:

* ``apex_orders_submitted_total{status}`` — counter
* ``apex_signals_total{strategy,action}`` — counter
* ``apex_risk_rejections_total{rule}`` — counter
* ``apex_circuit_breaker_state{layer}`` — gauge (0=closed/armed, 1=half_open, 2=open/tripped)
* ``apex_account_equity`` — gauge (float USD)
* ``apex_open_positions`` — gauge
* ``apex_learning_accuracy{strategy}`` — gauge
* ``apex_bar_latency_seconds`` — histogram (quote → bar)
* ``apex_signal_latency_seconds`` — histogram (bar → order submit)

``prometheus_client`` is an optional dependency. When missing, all
counters become silent no-ops so the rest of the pipeline keeps
running. The exporter HTTP server is started from ``main.py`` only if
``settings.monitoring.prometheus_port`` is non-zero.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    from collections.abc import Iterable

logger = structlog.get_logger(__name__)


class _NoOp:
    def labels(self, *args: Any, **kwargs: Any) -> _NoOp:
        return self

    def inc(self, amount: float = 1.0) -> None:
        pass

    def set(self, value: float) -> None:
        pass

    def observe(self, value: float) -> None:
        pass


def _metric(factory: Any, *args: Any, **kwargs: Any) -> Any:
    if factory is None:
        return _NoOp()
    try:
        return factory(*args, **kwargs)
    except Exception as exc:
        logger.warning("metrics.register_failed", name=args[0] if args else "?", error=str(exc))
        return _NoOp()


class Metrics:
    """Lazily-initialised Prometheus metric holder."""

    def __init__(self) -> None:
        try:
            from prometheus_client import (  # type: ignore[import-not-found]
                Counter,
                Gauge,
                Histogram,
            )

            self._enabled = True
        except Exception:
            Counter = Gauge = Histogram = None  # type: ignore[assignment]
            self._enabled = False

        self.orders_submitted = _metric(
            Counter, "apex_orders_submitted_total", "Submitted orders", ["status"]
        )
        self.signals_emitted = _metric(
            Counter,
            "apex_signals_total",
            "Signals emitted by strategies",
            ["strategy", "action"],
        )
        self.risk_rejections = _metric(
            Counter, "apex_risk_rejections_total", "Risk rule rejections", ["rule"]
        )
        self.circuit_breaker = _metric(
            Gauge,
            "apex_circuit_breaker_state",
            "Circuit breaker state (0=closed/armed, 1=half_open, 2=open/tripped)",
            ["layer"],
        )
        self.equity = _metric(Gauge, "apex_account_equity", "Account equity (USD)")
        self.positions_open = _metric(
            Gauge, "apex_open_positions", "Number of open positions"
        )
        self.learning_accuracy = _metric(
            Gauge, "apex_learning_accuracy", "Meta-learner OOS accuracy", ["strategy"]
        )
        self.bar_latency = _metric(
            Histogram, "apex_bar_latency_seconds", "Quote→bar latency"
        )
        self.signal_latency = _metric(
            Histogram,
            "apex_signal_latency_seconds",
            "Bar→order submit latency",
        )
        self.dlq_messages = _metric(
            Counter,
            "apex_bus_dlq_messages_total",
            "Messages escalated to the dead-letter queue",
            ["stream"],
        )
        # --- Performance analytics (camino al sistema excepcional) -----------
        self.sharpe_ratio = _metric(
            Gauge, "apex_sharpe_ratio", "Annualized Sharpe ratio per strategy", ["strategy"]
        )
        self.win_rate_pct = _metric(
            Gauge, "apex_win_rate_pct", "Win rate 0-1 per strategy", ["strategy"]
        )
        self.rr_ratio = _metric(
            Gauge, "apex_rr_ratio", "Realized risk/reward ratio per strategy", ["strategy"]
        )
        self.market_regime = _metric(
            Gauge,
            "apex_market_regime",
            "Market regime per symbol (0=unknown,1=ranging,2=trending,3=volatile)",
            ["symbol"],
        )
        self.trades_closed = _metric(
            Gauge, "apex_trades_closed_count", "Closed trades count per strategy", ["strategy"]
        )
        self.expected_value_usd = _metric(
            Gauge, "apex_expected_value_usd", "Expected value per trade in USD", ["strategy"]
        )
        self.tradingagents_score = _metric(
            Gauge,
            "apex_tradingagents_score",
            "TradingAgents conviction score per symbol (15=Sell…85=Buy)",
            ["symbol"],
        )

    def initialize_labels(self, strategy_ids: list[str]) -> None:
        """Pre-seed all known label combinations so metrics appear in Prometheus
        at value 0 from startup — Grafana shows 0 instead of 'No data'."""
        self.circuit_breaker.labels(layer="risk").set(0)
        for sid in strategy_ids:
            self.learning_accuracy.labels(strategy=sid).set(0)
            self.sharpe_ratio.labels(strategy=sid).set(0)
            self.win_rate_pct.labels(strategy=sid).set(0)
            self.rr_ratio.labels(strategy=sid).set(0)
            self.trades_closed.labels(strategy=sid).set(0)
            self.expected_value_usd.labels(strategy=sid).set(0)
            for action in ("enter_long", "enter_short", "exit_long", "exit_short"):
                self.signals_emitted.labels(strategy=sid, action=action)
        for status in ("pending", "submitted", "filled", "cancelled", "rejected", "expired"):
            self.orders_submitted.labels(status=status)
        for rule in (
            "max_position_size", "max_total_exposure", "max_drawdown",
            "max_open_positions", "max_consecutive_losses", "cooldown",
        ):
            self.risk_rejections.labels(rule=rule)

    @property
    def enabled(self) -> bool:
        return self._enabled


# Module-level singleton — imported throughout the code base.
metrics = Metrics()


def start_http_server(port: int) -> bool:
    """Start the Prometheus scrape endpoint on ``port``. Returns whether
    startup succeeded."""
    if port <= 0:
        logger.info("metrics.http_disabled")
        return False
    try:
        from prometheus_client import start_http_server as _start  # type: ignore[import-not-found]
    except Exception as exc:
        logger.warning("metrics.http_unavailable", error=str(exc))
        return False
    try:
        _start(port)
        logger.info("metrics.http_started", port=port)
        return True
    except Exception as exc:
        logger.warning("metrics.http_start_failed", port=port, error=str(exc))
        return False


def track_risk_rejections(rules: Iterable[str]) -> None:
    for rule in rules:
        metrics.risk_rejections.labels(rule=rule).inc()
