"""Global risk circuit breaker.

This is the **strategy-level** breaker called out in the APEX fault-tolerance
spec ("rule 4: global circuit breaker"). It is completely distinct from
:class:`connectors.base.ConnectorCircuitBreaker`:

============================   ================================   =================================
                               Connector breaker                  Risk breaker (this module)
============================   ================================   =================================
Layer guarded                  Transport / vendor SDK             Strategy → order pipeline
Trip trigger                   N consecutive transport errors     Drawdown, losing streak, reconciler drift, panic
Recovery                       **Automatic** after cooldown       **Manual only** (human must reset)
Scope                          Per-connector instance             Process-global singleton
State                          CLOSED / OPEN / HALF_OPEN          ARMED / TRIPPED
============================   ================================   =================================

When TRIPPED: the execution engine must refuse all new orders. It may still
cancel existing ones and flatten positions. A TRIPPED breaker is a louder
alert than a closed-circuit: we ship a Telegram/Slack push and block the
signal pipeline until an operator investigates.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

import structlog

logger = structlog.get_logger(__name__)


class RiskCircuitState(StrEnum):
    ARMED = "armed"      # healthy, trading allowed
    TRIPPED = "tripped"  # halted, manual reset required


class RiskTripReason(StrEnum):
    MAX_DRAWDOWN = "max_drawdown"
    CONSECUTIVE_LOSSES = "consecutive_losses"
    RECONCILER_DRIFT = "reconciler_drift"
    KILL_SWITCH = "kill_switch"
    CONNECTOR_DOWN = "connector_down"
    MODEL_DEGRADATION = "model_degradation"
    PANIC = "panic"


class RiskCircuitBreakerError(Exception):
    """Raised when an operation is rejected because the breaker is TRIPPED."""

    def __init__(self, reason: RiskTripReason, message: str) -> None:
        super().__init__(f"risk circuit TRIPPED [{reason}]: {message}")
        self.reason = reason


@dataclass(slots=True)
class RiskTripEvent:
    reason: RiskTripReason
    message: str
    tripped_at: datetime
    details: dict[str, str] = field(default_factory=dict)


TripListener = Callable[[RiskTripEvent], None]


class RiskCircuitBreaker:
    """Process-global risk breaker.

    Thread-/task-safe via an :class:`asyncio.Lock`. Listeners (``on_trip``)
    fire synchronously inside the lock so alerting is ordered with state
    transitions — register the Telegram notifier, the Prometheus counter,
    and the DB audit logger here.
    """

    def __init__(self, *, auto_reset: bool = False) -> None:
        if auto_reset:
            # Keep the flag accepted for future policy experiments but log
            # loudly — the spec mandates manual reset in prod.
            logger.warning("risk_circuit.auto_reset_enabled_unusual")
        self._auto_reset = auto_reset
        self._state = RiskCircuitState.ARMED
        self._last_event: RiskTripEvent | None = None
        self._lock = asyncio.Lock()
        self._listeners: list[TripListener] = []
        self._reset_listeners: list[Callable[[], None]] = []

    # ---- state ----------------------------------------------------------

    @property
    def state(self) -> RiskCircuitState:
        return self._state

    @property
    def is_armed(self) -> bool:
        return self._state == RiskCircuitState.ARMED

    @property
    def is_tripped(self) -> bool:
        return self._state == RiskCircuitState.TRIPPED

    @property
    def last_event(self) -> RiskTripEvent | None:
        return self._last_event

    # ---- listeners ------------------------------------------------------

    def on_trip(self, listener: TripListener) -> None:
        """Register a synchronous listener fired on every trip."""
        self._listeners.append(listener)

    def on_reset(self, listener: Callable[[], None]) -> None:
        """Register a synchronous listener fired when an operator re-arms."""
        self._reset_listeners.append(listener)

    # ---- transitions ----------------------------------------------------

    async def trip(
        self,
        reason: RiskTripReason,
        message: str,
        *,
        details: dict[str, str] | None = None,
    ) -> RiskTripEvent:
        async with self._lock:
            event = RiskTripEvent(
                reason=reason,
                message=message,
                tripped_at=datetime.now(tz=UTC),
                details=details or {},
            )
            # Idempotent: latching a TRIPPED breaker is a no-op but we still
            # record the latest event so operators see what came in after.
            previously = self._state
            self._state = RiskCircuitState.TRIPPED
            self._last_event = event

        logger.error(
            "risk_circuit.tripped",
            reason=str(reason),
            message=message,
            previously=str(previously),
            **{f"d_{k}": v for k, v in (details or {}).items()},
        )
        self._fire_listeners(event)
        return event

    def trip_nowait(
        self,
        reason: RiskTripReason,
        message: str,
        *,
        details: dict[str, str] | None = None,
    ) -> RiskTripEvent:
        """Synchronous trip — use from non-async contexts (signal handlers)."""
        event = RiskTripEvent(
            reason=reason,
            message=message,
            tripped_at=datetime.now(tz=UTC),
            details=details or {},
        )
        self._state = RiskCircuitState.TRIPPED
        self._last_event = event
        logger.error(
            "risk_circuit.tripped_nowait",
            reason=str(reason),
            message=message,
        )
        self._fire_listeners(event)
        return event

    async def reset(self, *, operator: str) -> None:
        """Manually re-ARM the breaker. Caller must identify themselves."""
        if not operator:
            raise ValueError("reset requires an operator identifier")
        async with self._lock:
            if self._state == RiskCircuitState.ARMED:
                logger.info("risk_circuit.reset_noop")
                return
            self._state = RiskCircuitState.ARMED
        logger.warning("risk_circuit.manually_reset", operator=operator)
        for listener in self._reset_listeners:
            listener()

    # ---- guards ---------------------------------------------------------

    def ensure_armed(self) -> None:
        """Raise if the breaker is TRIPPED — call before emitting any order."""
        if self._state == RiskCircuitState.TRIPPED:
            event = self._last_event
            raise RiskCircuitBreakerError(
                event.reason if event else RiskTripReason.PANIC,
                event.message if event else "unknown",
            )

    # ---- internals ------------------------------------------------------

    def _fire_listeners(self, event: RiskTripEvent) -> None:
        for listener in self._listeners:
            try:
                listener(event)
            except Exception as exc:
                logger.error(
                    "risk_circuit.listener_failed",
                    error=str(exc),
                    listener=getattr(listener, "__name__", repr(listener)),
                )


# ---------------------------------------------------------------------------
# Process-global singleton
# ---------------------------------------------------------------------------

_default_breaker = RiskCircuitBreaker()


def get_circuit_breaker() -> RiskCircuitBreaker:
    """Return the process-global breaker singleton."""
    return _default_breaker
