"""Risk layer.

Three responsibilities:

1. :class:`RiskEngine` — pre-trade validation against the six rules.
2. :class:`RiskCircuitBreaker` — global kill-switch that halts all strategy
   output when tripped; requires **manual** reset, in contrast to the
   auto-recovering :class:`ConnectorCircuitBreaker`.
3. :class:`PositionReconciler` — startup + periodic drift detection between
   broker truth and our ledger.
"""

from risk.circuit_breaker import (
    RiskCircuitBreaker,
    RiskCircuitBreakerError,
    RiskCircuitState,
    RiskTripReason,
)
from risk.engine import RiskDecision, RiskEngine, RiskRejection
from risk.reconciler import DriftReport, PositionReconciler

__all__ = [
    "DriftReport",
    "PositionReconciler",
    "RiskCircuitBreaker",
    "RiskCircuitBreakerError",
    "RiskCircuitState",
    "RiskDecision",
    "RiskEngine",
    "RiskRejection",
    "RiskTripReason",
]
