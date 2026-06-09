"""Execution engine — signals in, orders out.

Key properties:

* **Pre-write idempotency**: every order is persisted with
  ``OrderStatus.PENDING`` **before** we hit the broker. If the process
  dies between the broker accepting the order and the DB catching up,
  startup recovery can replay the UUID against the broker's
  ``get_order_by_client_id`` endpoint and heal the ledger.
* **Observable failures**: repo errors are logged + counted, not silently
  suppressed. A DB outage becomes a risk event, not ghost orders.
* **Dry-run honouring**: when ``settings.dry_run=True``, orders are built,
  logged, and persisted, but :meth:`BrokerConnector.place_order` is skipped.
* **Failure-tolerant**: risk rejections and broker errors don't crash the
  engine — they're logged, counted, and the signal is dropped.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Protocol

import structlog

from connectors import BrokerConnector, ConnectorError
from models import (
    AccountSnapshot,
    MarketRegime,
    Order,
    OrderStatus,
    OrderType,
    Position,
    Side,
    Signal,
    SignalAction,
    TimeInForce,
)

if TYPE_CHECKING:
    from ai_research.signal_filter import SignalFilter
    from feeds.aggregator import Bar
    from risk import RiskEngine, RiskRejection
    from strategies import BaseStrategy
    from streaming import StreamProducer

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Protocols — keep engine testable
# ---------------------------------------------------------------------------


class _Repo(Protocol):
    async def insert_signal(self, signal: Signal) -> None: ...

    async def upsert_order(self, order: Order) -> None: ...

    async def get_open_positions(self) -> list[Position]: ...

    async def get_open_orders(self) -> list[Order]: ...

    async def get_order_by_client_id(self, client_order_id: Any) -> Order | None: ...

    async def insert_risk_event(
        self,
        *,
        kind: str,
        message: str,
        rule: str | None = None,
        reason: str | None = None,
        context: dict[str, str] | None = None,
    ) -> None: ...


class _RegimeProvider(Protocol):
    def regime_for(self, symbol: str) -> MarketRegime: ...


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class ExecutionResult:
    signal: Signal
    order: Order | None = None
    rejected: bool = False
    rejections: tuple[RiskRejection, ...] = ()
    reason: str | None = None
    submitted: bool = False

    @property
    def approved(self) -> bool:
        return not self.rejected and self.order is not None


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class ExecutionEngine:
    """Coordinates strategies → risk → broker → ledger."""

    def __init__(
        self,
        *,
        connector: BrokerConnector,
        risk_engine: RiskEngine,
        strategies: list[BaseStrategy],
        orders_producer: StreamProducer | None = None,
        signals_producer: StreamProducer | None = None,
        repo: _Repo | None = None,
        regime_provider: _RegimeProvider | None = None,
        signal_filter: SignalFilter | None = None,
        dry_run: bool = False,
        account_cache_ttl_seconds: float = 1.0,
    ) -> None:
        self._connector = connector
        self._risk = risk_engine
        self._strategies = strategies
        self._orders_producer = orders_producer
        self._signals_producer = signals_producer
        self._repo = repo
        self._regime_provider = regime_provider
        self._signal_filter = signal_filter
        self._dry_run = dry_run
        self._cached_account: AccountSnapshot | None = None
        self._cached_account_at: float = 0.0
        # Tight default: 1s keeps equity fresh across rapid-fire bars.
        # Operators can relax it for high-freq strategies via settings.
        self._account_ttl = max(0.0, float(account_cache_ttl_seconds))
        self._lock = asyncio.Lock()

    # ---- startup recovery ----------------------------------------------

    async def resync_orders_on_startup(self) -> int:
        """Heal any orders left in PENDING from a previous crash.

        For each PENDING order in the ledger: probe the broker with
        ``get_order_by_client_id``. If the broker knows it → promote the
        ledger row to the broker's status. If not → mark REJECTED and
        record a risk event so ops can investigate.

        Returns the number of orders reconciled. No-op when there is no
        repo attached.
        """
        if self._repo is None:
            return 0

        try:
            open_orders = await self._repo.get_open_orders()
        except Exception as exc:
            logger.warning("execution.recovery.fetch_failed", error=str(exc))
            return 0

        pending = [
            o for o in open_orders
            if o.status in (OrderStatus.PENDING, OrderStatus.SUBMITTED)
        ]
        if not pending:
            return 0

        healed = 0
        for order in pending:
            try:
                broker = await self._connector.get_order_by_client_id(
                    order.client_order_id
                )
            except Exception as exc:
                logger.error(
                    "execution.recovery.broker_probe_failed",
                    client_order_id=str(order.client_order_id),
                    error=str(exc),
                )
                continue

            if broker is not None:
                # Broker has it — trust its status, update the ledger.
                merged = order.model_copy(
                    update={
                        "broker_order_id": broker.broker_order_id,
                        "status": broker.status,
                        "filled_quantity": broker.filled_quantity,
                        "average_fill_price": broker.average_fill_price,
                        "submitted_at": broker.submitted_at or order.submitted_at,
                        "updated_at": datetime.now(tz=UTC),
                    }
                )
                await self._safe_upsert_order(merged, context="recovery")
                healed += 1
                logger.info(
                    "execution.recovery.healed",
                    client_order_id=str(order.client_order_id),
                    broker_status=broker.status.value,
                )
            else:
                # Broker has no record — the pre-write happened but
                # place_order never reached the broker. Safe to mark
                # REJECTED and log so ops can audit.
                rejected = order.model_copy(
                    update={
                        "status": OrderStatus.REJECTED,
                        "updated_at": datetime.now(tz=UTC),
                    }
                )
                await self._safe_upsert_order(rejected, context="recovery")
                await self._safe_insert_risk_event(
                    kind="recovery",
                    message=(
                        f"PENDING order {order.client_order_id} not found at broker "
                        "— promoted to REJECTED"
                    ),
                    context={"client_order_id": str(order.client_order_id)},
                )
                healed += 1

        if healed:
            logger.warning("execution.recovery.completed", count=healed)
        return healed

    # ---- startup state seed --------------------------------------------

    async def seed_strategy_state_from_broker(self) -> int:
        """Seed strategy position state from current broker positions.

        On restart, strategy state is empty — all symbols appear flat.
        This causes EXIT signals to never fire for positions that survived
        the restart. Calling this after resync_orders_on_startup restores
        the correct long/short state so exits work on the first bar.

        Returns the number of positions seeded.
        """
        try:
            positions = await self._connector.get_positions()
        except Exception as exc:
            logger.warning("execution.seed_state.fetch_failed", error=str(exc))
            return 0

        seeded = 0
        for pos in positions:
            if pos.quantity == 0:
                continue
            side = Side.BUY if pos.quantity > 0 else Side.SELL
            self.acknowledge_fill(pos.symbol, side)
            logger.info(
                "execution.seed_state.seeded",
                symbol=pos.symbol,
                side=side.value,
                qty=str(pos.quantity),
            )
            seeded += 1

        if seeded:
            logger.info("execution.seed_state.completed", seeded=seeded)
        return seeded

    # ---- order fill poller ---------------------------------------------

    async def poll_pending_orders(self) -> int:
        """Probe the broker for every PENDING/SUBMITTED order and update the ledger.

        Runs every few seconds during live trading so fills, cancellations, and
        rejections are reflected immediately — without waiting for the next startup
        recovery. Calls acknowledge_fill() when a fill is detected so strategies
        and the account cache stay in sync.

        Returns the number of orders whose status changed.
        """
        if self._repo is None:
            return 0

        try:
            open_orders = await self._repo.get_open_orders()
        except Exception as exc:
            logger.warning("execution.fill_poll.fetch_failed", error=str(exc))
            return 0

        if not open_orders:
            return 0

        resolved = 0
        for order in open_orders:
            try:
                broker = await self._connector.get_order_by_client_id(
                    order.client_order_id
                )
            except Exception as exc:
                logger.warning(
                    "execution.fill_poll.probe_failed",
                    client_order_id=str(order.client_order_id),
                    error=str(exc),
                )
                continue

            if broker is None:
                updated = order.model_copy(update={
                    "status": OrderStatus.REJECTED,
                    "updated_at": datetime.now(tz=UTC),
                })
                await self._safe_upsert_order(updated, context="fill_poll")
                resolved += 1
                continue

            if broker.status == order.status:
                continue

            merged = order.model_copy(update={
                "broker_order_id": broker.broker_order_id,
                "status": broker.status,
                "filled_quantity": broker.filled_quantity,
                "average_fill_price": broker.average_fill_price,
                "submitted_at": broker.submitted_at or order.submitted_at,
                "filled_at": broker.filled_at,
                "updated_at": datetime.now(tz=UTC),
            })
            await self._safe_upsert_order(merged, context="fill_poll")
            resolved += 1

            if broker.status == OrderStatus.FILLED:
                logger.info(
                    "execution.fill_confirmed",
                    symbol=order.symbol,
                    side=order.side.value,
                    filled_qty=str(broker.filled_quantity),
                    avg_price=str(broker.average_fill_price),
                )
                self.acknowledge_fill(order.symbol, order.side)

        return resolved

    # ---- strategy ingestion --------------------------------------------

    async def on_bar(self, bar: Bar) -> list[ExecutionResult]:
        """Feed a bar through every strategy and process the resulting signals."""
        regime = (
            self._regime_provider.regime_for(bar.symbol)
            if self._regime_provider
            else MarketRegime.UNKNOWN
        )
        results: list[ExecutionResult] = []
        for strategy in self._strategies:
            if bar.symbol not in strategy.symbols:
                continue
            for sig in strategy.handle(bar, regime=regime):
                results.append(await self.process_signal(sig, reference_price=bar.close))
        return results

    # ---- signal handling -----------------------------------------------

    async def process_signal(
        self,
        signal: Signal,
        *,
        reference_price: Decimal,
    ) -> ExecutionResult:
        async with self._lock:
            await self._safe_insert_signal(signal)
            await self._safe_publish_signal(signal)

            account = await self._get_account()
            positions = await self._get_positions()

            decision = self._risk.check(
                signal,
                account=account,
                positions=positions,
                reference_price=reference_price,
            )

            if not decision.approved:
                reasons = "; ".join(r.message for r in decision.rejections)
                logger.info(
                    "execution.signal_rejected",
                    symbol=signal.symbol,
                    action=signal.action.value,
                    reasons=reasons,
                )
                await self._safe_insert_risk_event(
                    kind="rejection",
                    rule=decision.rejections[0].rule if decision.rejections else None,
                    message=reasons,
                )
                return ExecutionResult(
                    signal=signal,
                    rejected=True,
                    rejections=decision.rejections,
                    reason=reasons,
                )

            # Claude signal filter — only for ENTER signals, exits always pass.
            if self._signal_filter is not None:
                filter_decision = await self._signal_filter.should_enter(
                    signal, reference_price
                )
                if not filter_decision.approved:
                    logger.info(
                        "execution.signal_filter_denied",
                        symbol=signal.symbol,
                        action=signal.action.value,
                        reason=filter_decision.reason,
                        cached=filter_decision.cached,
                    )
                    await self._safe_insert_risk_event(
                        kind="filter_denial",
                        message=filter_decision.reason,
                        context={"symbol": signal.symbol, "action": signal.action.value},
                    )
                    return ExecutionResult(
                        signal=signal,
                        rejected=True,
                        reason=f"signal_filter: {filter_decision.reason}",
                    )

            order = self._build_order(signal, sized_qty=decision.sized_quantity)

            # Alpaca rejects orders with notional < $1. Skip silently.
            if order.quantity * reference_price < Decimal("1"):
                logger.warning(
                    "execution.below_min_notional",
                    symbol=order.symbol,
                    qty=str(order.quantity),
                    notional=str(order.quantity * reference_price),
                )
                return ExecutionResult(signal=signal, reason="below_min_notional")

            # CRITICAL: persist with PENDING status BEFORE hitting the broker.
            # If this write fails and we have a repo, we abort — better to
            # drop a signal than to end up with a broker order the ledger
            # can never correlate on restart.
            pre_write_ok = await self._pre_write_order(order)
            if not pre_write_ok and self._repo is not None:
                logger.error(
                    "execution.pre_write_failed",
                    client_order_id=str(order.client_order_id),
                    symbol=order.symbol,
                )
                return ExecutionResult(
                    signal=signal,
                    order=None,
                    reason="pre_write_failed",
                )

            if self._dry_run:
                logger.info(
                    "execution.dry_run_order",
                    client_order_id=str(order.client_order_id),
                    symbol=order.symbol,
                    side=order.side.value,
                    qty=str(order.quantity),
                )
                return ExecutionResult(signal=signal, order=order)

            try:
                submitted = await self._connector.place_order(order)
            except ConnectorError as exc:
                logger.error(
                    "execution.submit_failed",
                    client_order_id=str(order.client_order_id),
                    error=str(exc),
                )
                # Leave the PENDING row in place — startup recovery will
                # probe the broker and either promote it (if the order
                # actually went through) or REJECT it.
                await self._safe_insert_risk_event(
                    kind="submit_error",
                    message=str(exc),
                    context={"client_order_id": str(order.client_order_id)},
                )
                return ExecutionResult(signal=signal, order=order, reason=str(exc))

            await self._safe_upsert_order(submitted, context="post_submit")
            await self._safe_publish_order(submitted)

            logger.info(
                "execution.submitted",
                client_order_id=str(submitted.client_order_id),
                broker_order_id=submitted.broker_order_id,
                symbol=submitted.symbol,
                status=submitted.status.value,
            )
            return ExecutionResult(signal=signal, order=submitted, submitted=True)

    # ---- helpers --------------------------------------------------------

    def _build_order(
        self, signal: Signal, *, sized_qty: Decimal | None
    ) -> Order:
        side = _signal_side(signal.action)
        qty = sized_qty or signal.quantity_hint or Decimal("0.0001")
        return Order(
            signal_id=signal.id,
            symbol=signal.symbol,
            side=side,
            order_type=OrderType.MARKET,
            quantity=qty,
            time_in_force=TimeInForce.DAY,
            status=OrderStatus.PENDING,
        )

    async def _pre_write_order(self, order: Order) -> bool:
        """Persist an order in PENDING status. Returns True on success
        or when no repo is configured (tests / degraded mode)."""
        if self._repo is None:
            return True
        try:
            await self._repo.upsert_order(order)
            return True
        except Exception as exc:
            logger.error(
                "execution.pre_write_failed_exc",
                client_order_id=str(order.client_order_id),
                error=str(exc),
            )
            return False

    async def _safe_upsert_order(self, order: Order, *, context: str) -> None:
        if self._repo is None:
            return
        try:
            await self._repo.upsert_order(order)
        except Exception as exc:
            logger.error(
                "execution.upsert_failed",
                context=context,
                client_order_id=str(order.client_order_id),
                error=str(exc),
            )

    async def _safe_insert_signal(self, signal: Signal) -> None:
        if self._repo is None:
            return
        try:
            await self._repo.insert_signal(signal)
        except Exception as exc:
            logger.warning("execution.signal_persist_failed", error=str(exc))

    async def _safe_publish_signal(self, signal: Signal) -> None:
        if self._signals_producer is None:
            return
        try:
            await self._signals_producer.publish("signal", signal)
        except Exception as exc:
            logger.warning("execution.signal_publish_failed", error=str(exc))

    async def _safe_publish_order(self, order: Order) -> None:
        if self._orders_producer is None:
            return
        try:
            await self._orders_producer.publish("order", order)
        except Exception as exc:
            logger.warning("execution.order_publish_failed", error=str(exc))

    async def _safe_insert_risk_event(
        self,
        *,
        kind: str,
        message: str,
        rule: str | None = None,
        reason: str | None = None,
        context: dict[str, str] | None = None,
    ) -> None:
        if self._repo is None:
            return
        try:
            await self._repo.insert_risk_event(
                kind=kind,
                message=message,
                rule=rule,
                reason=reason,
                context=context,
            )
        except Exception as exc:
            logger.warning("execution.risk_event_persist_failed", error=str(exc))

    async def refresh_account(self) -> AccountSnapshot:
        """Force-refresh the equity cache. Use after any fill."""
        self._cached_account = await self._connector.get_equity()
        loop = asyncio.get_running_loop()
        self._cached_account_at = loop.time()
        return self._cached_account

    async def _get_account(self) -> AccountSnapshot:
        loop = asyncio.get_running_loop()
        now = loop.time()
        if (
            self._cached_account is None
            or now - self._cached_account_at > self._account_ttl
        ):
            self._cached_account = await self._connector.get_equity()
            self._cached_account_at = now
        return self._cached_account

    @property
    def account_cache_age_seconds(self) -> float:
        """Exposed for metrics/dashboard."""
        if self._cached_account_at == 0.0:
            return float("inf")
        return asyncio.get_running_loop().time() - self._cached_account_at

    async def _get_positions(self) -> list[Position]:
        try:
            if self._repo is not None:
                return await self._repo.get_open_positions()
        except Exception as exc:
            logger.warning("execution.repo_positions_failed", error=str(exc))
        return await self._connector.get_positions()

    # ---- lifecycle hooks -----------------------------------------------

    def acknowledge_fill(self, symbol: str, side: Side | None) -> None:
        """Notify every strategy of a fill, and invalidate the equity cache
        so the next signal sees fresh buying power."""
        for s in self._strategies:
            try:
                s.acknowledge_fill(symbol, side)
            except Exception as exc:
                logger.warning("execution.ack_fill_failed", strategy=s.strategy_id, error=str(exc))
        self._cached_account_at = 0.0  # force refresh on next _get_account


# ---------------------------------------------------------------------------
# Signal → Side mapping
# ---------------------------------------------------------------------------


def _signal_side(action: SignalAction) -> Side:
    # Match expression keeps the exhaustiveness check visible.
    match action:
        case SignalAction.ENTER_LONG:
            return Side.BUY
        case SignalAction.ENTER_SHORT:
            return Side.SELL
        case SignalAction.EXIT_LONG:
            return Side.SELL
        case SignalAction.EXIT_SHORT:
            return Side.BUY
    # pragma: no cover — exhaustive
    raise ValueError(f"unhandled signal action: {action}")


# Touch reference types to keep linters quiet in this file.
_ = (AccountSnapshot, datetime, timezone, Any)
