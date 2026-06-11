"""Structured logging — dual-mode renderer.

* **Dev (``app.json_logs=false``)**: colourised single-line key/value renderer
  for local tailing. Timestamps in local tz.
* **Prod (``app.json_logs=true``)**: JSON-per-line on stdout for Loki/ELK.
  Timestamps in ISO-8601 UTC.

In addition we expose :class:`BootLogger` — a tiny helper that emits the
boot-sequence lines exactly as the APEX spec requires, no matter what mode
the rest of the app is running in. Operators rely on grepping those lines.
"""

from __future__ import annotations

import logging
import sys
from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    from config import AppConfig

# ---------------------------------------------------------------------------
# Public configuration entry point
# ---------------------------------------------------------------------------


def configure_logging(cfg: AppConfig) -> None:
    """Idempotent — safe to call from tests and main.py."""
    level = getattr(logging, cfg.log_level.upper(), logging.INFO)

    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=level,
        force=True,
    )

    # HTTP client libraries log full request URLs at INFO, which leaks API
    # keys passed as query params (e.g. FMP's ?apikey=...). Secrets must
    # never reach the logs — keep these loggers at WARNING or above.
    for noisy in ("httpx", "httpcore", "urllib3", "websockets.client"):
        logging.getLogger(noisy).setLevel(max(level, logging.WARNING))

    processors: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
    ]

    if cfg.json_logs:
        processors.append(structlog.processors.JSONRenderer())
    else:
        processors.append(
            structlog.dev.ConsoleRenderer(colors=sys.stdout.isatty())
        )

    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )


# ---------------------------------------------------------------------------
# Boot sequence helper
# ---------------------------------------------------------------------------


class BootLogger:
    """Emit the APEX boot banner exactly as the spec requires.

    The spec pins this output verbatim::

        [INFO] Connected to Alpaca paper trading
        [INFO] Risk engine initialized: max_dd=20%, max_pos=3
        [INFO] Circuit breaker: ARMED
        [INFO] Reconciler: positions synced (0 open)
        [INFO] Awaiting market data...

    To stay reliable regardless of structlog configuration, we write
    directly to stdout — structured logs still fire in parallel via the
    ``_log`` companion call for machine consumption.
    """

    _log = structlog.get_logger("apex.boot")

    @classmethod
    def connected(cls, broker: str, mode: str) -> None:
        cls._emit(f"Connected to {broker.title()} {mode} trading")
        cls._log.info("boot.connected", broker=broker, mode=mode)

    @classmethod
    def risk_initialized(cls, *, max_dd_pct: float, max_positions: int) -> None:
        dd = round(max_dd_pct * 100)
        cls._emit(f"Risk engine initialized: max_dd={dd}%, max_pos={max_positions}")
        cls._log.info(
            "boot.risk_initialized",
            max_dd_pct=max_dd_pct,
            max_positions=max_positions,
        )

    @classmethod
    def breaker_armed(cls) -> None:
        cls._emit("Circuit breaker: ARMED")
        cls._log.info("boot.breaker_armed")

    @classmethod
    def reconciler_synced(cls, open_positions: int) -> None:
        cls._emit(f"Reconciler: positions synced ({open_positions} open)")
        cls._log.info("boot.reconciler_synced", open_positions=open_positions)

    @classmethod
    def awaiting_market_data(cls) -> None:
        cls._emit("Awaiting market data...")
        cls._log.info("boot.awaiting_market_data")

    @staticmethod
    def _emit(message: str) -> None:
        # Plain stdout so operators can grep literal boot lines even when the
        # structlog renderer is set to JSON.
        print(f"[INFO] {message}", flush=True)
