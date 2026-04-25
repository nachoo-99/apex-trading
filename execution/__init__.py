"""Signal → risk → order pipeline.

The execution engine is the component that actually moves money. It:

1. Consumes the ``signals`` Redis stream.
2. Runs each signal through :class:`RiskEngine.check`.
3. Builds an :class:`Order` with a fresh ``client_order_id`` (idempotency).
4. Pre-submits to the broker connector via ``place_order``.
5. Persists the order + any fills to Postgres.
6. Publishes ``orders`` and ``fills`` downstream for the dashboard and
   learning module to consume.

It also runs the strategy loop inline — bars flow into the strategies and
signals come straight out, so Phase 2 can operate either with a running
Redis bus (production) or with in-process pub/sub (tests and dry-runs).
"""

from execution.engine import ExecutionEngine, ExecutionResult

__all__ = ["ExecutionEngine", "ExecutionResult"]
