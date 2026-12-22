"""Broker-agnostic connector contract.

Every concrete connector extends :class:`BrokerConnector`. The ABC owns three
cross-cutting concerns so no subclass has to reinvent them:

* **Retry with exponential backoff** (:meth:`_with_retry`) — delegates to
  ``tenacity``. Subclasses opt in per-method.
* **Per-connector circuit breaker** (:class:`ConnectorCircuitBreaker`) — if
  the same broker has failed repeatedly, we stop hammering it and fail fast
  until a recovery window elapses. This is *separate* from the *global* risk
  circuit breaker (``risk/circuit_breaker.py``); the connector CB guards the
  transport, the risk CB guards the strategy.
* **Heartbeat** (:meth:`start_heartbeat`) — background task that pings the
  broker every N seconds and trips the connector CB on repeated failures.

Subclasses implement the five required methods from the APEX spec:
``place_order``, ``cancel_order``, ``get_positions``, ``get_equity``,
``stream_prices``.
"""

from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from enum import StrEnum
from time import monotonic
from typing import TYPE_CHECKING, Any, TypeVar

import structlog
from tenacity import (
    AsyncRetrying,
    retry_if_exception_type,
    retry_if_not_exception_type,
    stop_after_attempt,
    wait_exponential,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
    from types import TracebackType
    from uuid import UUID

    from models import AccountSnapshot, Order, Position, Quote

logger = structlog.get_logger(__name__)

T = TypeVar("T")


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class ConnectorError(Exception):
    """Base error for any connector issue."""


class AuthenticationError(ConnectorError):
    """Credentials missing/invalid. Never retried."""


class OrderRejectedError(ConnectorError):
    """Broker rejected an order."""

    def __init__(self, client_order_id: UUID | str | None, reason: str) -> None:
        super().__init__(f"Order {client_order_id!r} rejected: {reason}")
        self.client_order_id = client_order_id
        self.reason = reason


class DuplicateOrderError(ConnectorError):
    """Client order id already exists at the broker. Idempotency guard hit."""


class RateLimitedError(ConnectorError):
    """Broker signalled rate-limit. Retry with longer backoff."""


class MarketDataError(ConnectorError):
    """Market-data call failed."""


# ---------------------------------------------------------------------------
# Per-connector circuit breaker
# ---------------------------------------------------------------------------


class ConnectorCircuitState(StrEnum):
    CLOSED = "closed"     # healthy
    OPEN = "open"         # failing fast
    HALF_OPEN = "half_open"  # probing for recovery


@dataclass(slots=True)
class ConnectorCircuitBreaker:
    """Classic 3-state breaker for transport-level failures.

    Not to be confused with the global risk breaker. This one guards the
    connector socket/HTTP layer and flips automatically; the risk one guards
    the strategy layer and requires manual reset.
    """

    failure_threshold: int = 5
    recovery_seconds: float = 60.0
    state: ConnectorCircuitState = ConnectorCircuitState.CLOSED
    failures: int = 0
    opened_at: float = 0.0

    def record_success(self) -> None:
        self.failures = 0
        if self.state != ConnectorCircuitState.CLOSED:
            self.state = ConnectorCircuitState.CLOSED
            logger.info("connector.breaker_closed")

    def record_failure(self) -> None:
        self.failures += 1
        if (
            self.state == ConnectorCircuitState.CLOSED
            and self.failures >= self.failure_threshold
        ):
            self.state = ConnectorCircuitState.OPEN
            self.opened_at = monotonic()
            logger.error("connector.breaker_opened", failures=self.failures)

    def allow(self) -> bool:
        """Return True if a call may proceed."""
        if self.state == ConnectorCircuitState.CLOSED:
            return True
        if self.state == ConnectorCircuitState.OPEN:
            if monotonic() - self.opened_at >= self.recovery_seconds:
                self.state = ConnectorCircuitState.HALF_OPEN
                logger.warning("connector.breaker_half_open")
                return True
            return False
        # HALF_OPEN — one probe allowed; caller's result will close or re-open.
        return True


# ---------------------------------------------------------------------------
# Base connector
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class RetryPolicy:
    max_attempts: int = 5
    initial_backoff_seconds: float = 0.5
    max_backoff_seconds: float = 30.0


class BrokerConnector(ABC):
    """Abstract contract every broker integration must satisfy.

    Attributes
    ----------
    name:
        Short identifier (``"alpaca"``, ``"binance"``, ``"iol"``). Used in
        logs, metrics, and persisted records.
    breaker:
        The transport-level :class:`ConnectorCircuitBreaker`. Subclasses
        wrap broker calls via :meth:`_guarded_call`.
    """

    name: str
    # True only when orders are filled in memory and can't reach a real broker.
    simulated: bool = False
    # Can hold negative positions. When False the engine drops short entries.
    supports_short: bool = True
    # Accepts STOP orders that rest at the broker. When True the engine leaves
    # one behind every open trade.
    native_stops: bool = False
    # Decimals the broker accepts in a quantity.
    quantity_decimals: int = 4

    def __init__(
        self,
        *,
        retry: RetryPolicy | None = None,
        breaker: ConnectorCircuitBreaker | None = None,
        heartbeat_interval_seconds: float = 30.0,
    ) -> None:
        self._retry = retry or RetryPolicy()
        self.breaker = breaker or ConnectorCircuitBreaker()
        self._heartbeat_interval = heartbeat_interval_seconds
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._connected: bool = False
        self._log = logger.bind(connector=self.__class__.name)

    # ------------------------------------------------------------ lifecycle

    @abstractmethod
    async def connect(self) -> None:
        """Establish connection and authenticate. Must be idempotent."""

    @abstractmethod
    async def disconnect(self) -> None:
        """Release sockets / clients. Must be idempotent."""

    # ---- Required APEX methods ------------------------------------------

    @abstractmethod
    async def place_order(self, order: Order) -> Order: ...

    @abstractmethod
    async def cancel_order(self, broker_order_id: str) -> bool: ...

    @abstractmethod
    async def get_positions(self) -> list[Position]: ...

    @abstractmethod
    async def get_equity(self) -> AccountSnapshot: ...

    @abstractmethod
    def stream_prices(self, symbols: Sequence[str]) -> AsyncIterator[Quote]: ...

    # ---- Optional helpers a connector can override ----------------------

    async def get_order_by_client_id(self, client_order_id: UUID) -> Order | None:
        """Lookup an order by our ``client_order_id`` for idempotency checks.

        Default returns None — subclasses should override where the broker
        exposes it. If unsupported, the execution engine will degrade to a
        "best effort" idempotency guard (dedup by Redis set of in-flight IDs).
        """
        return None

    async def get_historical_bars(self, symbol: str, limit: int = 60) -> list[Any]:
        """Fetch the last ``limit`` 1-minute bars for strategy feature warm-up.

        Returns an empty list for connectors that do not support historical data
        (dry-run, IOL, tests) so callers never need to branch on connector type.
        """
        return []

    async def heartbeat(self) -> bool:
        """Single heartbeat probe. Default calls ``get_equity``."""
        try:
            await self.get_equity()
        except Exception as exc:
            self._log.warning("heartbeat.failed", error=str(exc))
            return False
        return True

    # ---- Heartbeat task -------------------------------------------------

    def start_heartbeat(self) -> None:
        """Start the background heartbeat task (idempotent)."""
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            return
        self._heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(), name=f"{self.__class__.name}-heartbeat"
        )

    async def stop_heartbeat(self) -> None:
        if self._heartbeat_task is None:
            return
        self._heartbeat_task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await self._heartbeat_task
        self._heartbeat_task = None

    async def _heartbeat_loop(self) -> None:
        log = self._log.bind(task="heartbeat")
        log.info("heartbeat.started", interval_s=self._heartbeat_interval)
        try:
            while True:
                await asyncio.sleep(self._heartbeat_interval)
                ok = await self.heartbeat()
                if ok:
                    self.breaker.record_success()
                    log.debug("heartbeat.ok")
                else:
                    self.breaker.record_failure()
        except asyncio.CancelledError:
            log.info("heartbeat.stopped")
            raise

    # ---- Retry + breaker wrapping ---------------------------------------

    async def _guarded_call(
        self,
        op: str,
        coro_factory: Callable[[], Awaitable[T]],
        *,
        retry_on: tuple[type[Exception], ...] = (ConnectorError, OSError),
        no_retry: tuple[type[Exception], ...] = (
            AuthenticationError,
            OrderRejectedError,
            DuplicateOrderError,
        ),
    ) -> T:
        """Execute ``coro_factory`` with breaker + retry.

        Fails fast with :class:`ConnectorError` if the breaker is OPEN.
        """
        if not self.breaker.allow():
            raise ConnectorError(
                f"{self.__class__.name}:{op} circuit is OPEN — failing fast"
            )
        log = self._log.bind(op=op)

        async def _once() -> T:
            try:
                result = await coro_factory()
            except no_retry:
                self.breaker.record_failure()
                raise
            except Exception:
                self.breaker.record_failure()
                raise
            self.breaker.record_success()
            return result

        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(self._retry.max_attempts),
            wait=wait_exponential(
                multiplier=self._retry.initial_backoff_seconds,
                min=self._retry.initial_backoff_seconds,
                max=self._retry.max_backoff_seconds,
            ),
            retry=retry_if_exception_type(retry_on) & retry_if_not_exception_type(no_retry),
            reraise=True,
            before_sleep=lambda rs: log.warning(
                "op.retrying",
                attempt=rs.attempt_number,
                error=str(rs.outcome.exception()) if rs.outcome else "",
            ),
        ):
            with attempt:
                return await _once()
        raise ConnectorError(f"{op}: retry loop exited unexpectedly")  # pragma: no cover

    # ---- Context-manager sugar ------------------------------------------

    async def __aenter__(self) -> BrokerConnector:
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.stop_heartbeat()
        await self.disconnect()

    @asynccontextmanager
    async def session(self) -> AsyncIterator[BrokerConnector]:
        await self.connect()
        try:
            yield self
        finally:
            await self.stop_heartbeat()
            await self.disconnect()


# ---------------------------------------------------------------------------
# Type stub for subclasses that want stronger typing on the registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ConnectorRegistration:
    """Metadata describing a concrete connector — useful for CLI/config wiring."""

    name: str
    supports_streaming: bool = True
    supports_client_order_id: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)
