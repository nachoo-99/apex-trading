"""Execution engine — signals in, orders out.

Key properties:

* **Pre-write idempotency**: every order is persisted with
  ``OrderStatus.PENDING`` **before** we hit the broker. If the process
  dies between the broker accepting the order and the DB catching up,
  startup recovery can replay the UUID against the broker's
  ``get_order_by_client_id`` endpoint and heal the ledger.
* **Observable failures**: repo errors are logged + counted, not silently
  suppressed. A DB outage becomes a risk event, not ghost orders.
* **Dry-run honouring**: when ``settings.dry_run=True``, orders only go to a
  connector that declares itself ``simulated``. With any other connector they
  are built, logged and persisted, but never placed.
* **Trade recording**: every fill, immediate or polled, goes through
  :meth:`ExecutionEngine._settle`, which stores the round-trip, updates the
  ledger position and feeds losses to the risk engine.
* **Stop-loss enforcement**: at every bar close, open trades whose stop was
  reached are sold at market. That stop only works while the bot is running
  and receiving prices, so where the broker supports it
  (``connector.native_stops``) a stop order also rests there. It is an ordinary
  order row, which the fill poller settles like any other.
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

from connectors import BrokerConnector, ConnectorError, OrderRejectedError
from execution.trade_book import ENTRY_ACTIONS, TradeBook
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
    Trade,
)

if TYPE_CHECKING:
    from ai_research.signal_filter import SignalFilter
    from feeds.aggregator import Bar
    from risk import RiskEngine, RiskRejection
    from strategies import BaseStrategy
    from streaming import StreamProducer

logger = structlog.get_logger(__name__)

# ``Signal.metadata["trigger"]`` of the exits that rest at the broker.
NATIVE_STOP_TRIGGER = "native_stop"


# ---------------------------------------------------------------------------
# Protocols — keep engine testable
# ---------------------------------------------------------------------------


class _Repo(Protocol):
    async def insert_signal(self, signal: Signal) -> None: ...

    async def upsert_order(self, order: Order) -> None: ...

    async def get_open_positions(self) -> list[Position]: ...

    async def upsert_position(self, position: Position) -> None: ...

    async def close_position(self, symbol: str) -> None: ...

    async def get_signal(self, signal_id: Any) -> Signal | None: ...

    async def record_fill(self, order: Order, trades: list[Trade]) -> None: ...

    async def get_open_trades(self, *, simulated: bool) -> list[Trade]: ...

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
        self._simulated = bool(getattr(connector, "simulated", False))
        self._trades = TradeBook()
        # (strategy, symbol) with an exit sent and not resolved yet. A second
        # exit would sell twice and open a position in the other direction.
        self._exits_in_flight: set[tuple[str, str]] = set()
        # (strategy, symbol) → the stop order resting at the broker, with the
        # signal it was stored under.
        self._native_stops: dict[tuple[str, str], tuple[Order, Signal]] = {}
        self._cached_account: AccountSnapshot | None = None
        self._cached_account_at: float = 0.0
        # Tight default: 1s keeps equity fresh across rapid-fire bars.
        # Operators can relax it for high-freq strategies via settings.
        self._account_ttl = max(0.0, float(account_cache_ttl_seconds))
        self._lock = asyncio.Lock()

    # ---- open trades ----------------------------------------------------

    async def load_open_trades(self) -> int:
        """Load the round-trips that were open when the process stopped.

        A trade whose symbol the broker no longer holds was closed outside the
        bot. It is left out, so its exit can't open a position by accident.
        """
        if self._repo is None:
            return 0
        trades = await self._repo.get_open_trades(simulated=self._simulated)
        self._trades.load(trades)
        # An order still open in the ledger, such as a resting stop, may be what
        # closed the position. resync_orders_on_startup settles it.
        unsettled = {o.symbol for o in await self._repo.get_open_orders()}
        trades = await self._drop_orphan_trades(trades, keep=unsettled)
        for trade in trades:
            entry = await self._repo.get_signal(trade.signal_id) if trade.signal_id else None
            self._register_stop(trade, entry)
        logger.info("execution.open_trades_loaded", count=len(trades))
        return len(trades)

    async def _drop_orphan_trades(
        self, trades: list[Trade], *, keep: set[str] | None = None
    ) -> list[Trade]:
        """Forget the trades whose symbol the broker no longer holds."""
        held = {p.symbol for p in await self._connector.get_positions() if not p.is_flat}
        orphans = {
            t.symbol
            for t in trades
            if t.symbol not in held | (keep or set())
            and self._trades.net_quantity(t.symbol) != 0
        }
        if orphans:
            logger.warning("execution.open_trades_without_position", symbols=sorted(orphans))
            trades = [t for t in trades if t.symbol not in orphans]
            self._trades.load(trades)
        return trades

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
            if o.status
            in (OrderStatus.PENDING, OrderStatus.SUBMITTED, OrderStatus.PARTIALLY_FILLED)
        ]
        if not pending:
            return 0

        healed = 0
        for order in pending:
            signal = await self._signal_for(order)
            if signal is not None and _is_native_stop(signal):
                # Known before the probe: if it fails, no second stop is sent.
                self._native_stops[(signal.strategy_id, signal.symbol)] = (order, signal)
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
                merged = _with_broker_state(order, broker)
                await self._settle(merged, signal, context="recovery")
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
                await self._settle(rejected, signal, context="recovery")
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
        unsettled = {o.symbol for o in await self._repo.get_open_orders()}
        await self._drop_orphan_trades(self._trades.all_open(), keep=unsettled)
        return healed

    # ---- startup state seed --------------------------------------------

    async def seed_strategy_state_from_broker(self) -> int:
        """Seed strategy position state from current broker positions.

        On restart, strategy state is empty — all symbols appear flat.
        This causes EXIT signals to never fire for positions that survived
        the restart. Calling this after resync_orders_on_startup restores
        the correct long/short state so exits work on the first bar.

        Where open trades are known, only the strategy that owns each one is
        seeded. A position without trades is given to every strategy.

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
            if not self._trades.for_symbol(pos.symbol):
                self.acknowledge_fill(pos.symbol, side)
            logger.info(
                "execution.seed_state.seeded",
                symbol=pos.symbol,
                side=side.value,
                qty=str(pos.quantity),
            )
            seeded += 1

        for strategy in self._strategies:
            for symbol in strategy.symbols:
                trade = self._trades.get(strategy.context.strategy_id, symbol)
                if trade is not None:
                    strategy.acknowledge_fill(symbol, trade.side)

        if seeded:
            logger.info("execution.seed_state.completed", seeded=seeded)
        return seeded

    # ---- order fill poller ---------------------------------------------

    async def poll_pending_orders(self) -> int:
        """Probe the broker for every PENDING/SUBMITTED order and update the ledger.

        Runs every few seconds during live trading so fills, cancellations, and
        rejections are reflected immediately — without waiting for the next startup
        recovery. Fills are settled: the trade is recorded and the strategy, the
        ledger and the account cache are brought in sync.

        Returns the number of orders whose status changed.
        """
        if self._repo is None:
            return 0
        # Same lock as process_signal: otherwise an order that is persisted but
        # not placed yet would look unknown to the broker and be REJECTED.
        async with self._lock:
            return await self._poll_pending_orders(self._repo)

    async def _poll_pending_orders(self, repo: _Repo) -> int:
        try:
            open_orders = await repo.get_open_orders()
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
                await self._settle(updated, await self._signal_for(order), context="fill_poll")
                resolved += 1
                continue

            if broker.status == order.status:
                continue

            merged = _with_broker_state(order, broker)
            if not await self._settle(
                merged, await self._signal_for(order), context="fill_poll"
            ):
                continue
            resolved += 1

            if broker.status == OrderStatus.FILLED:
                logger.info(
                    "execution.fill_confirmed",
                    symbol=order.symbol,
                    side=order.side.value,
                    filled_qty=str(broker.filled_quantity),
                    avg_price=str(broker.average_fill_price),
                )

        return resolved

    # ---- strategy ingestion --------------------------------------------

    async def on_bar(self, bar: Bar) -> list[ExecutionResult]:
        """Enforce stops, then feed the bar through every strategy."""
        regime = (
            self._regime_provider.regime_for(bar.symbol)
            if self._regime_provider
            else MarketRegime.UNKNOWN
        )
        results = await self._enforce_stops(bar)
        await self._ensure_native_stops(bar.symbol)
        for strategy in self._strategies:
            if bar.symbol not in strategy.symbols:
                continue
            for sig in strategy.handle(bar, regime=regime):
                results.append(await self.process_signal(sig, reference_price=bar.close))
        return results

    async def _enforce_stops(self, bar: Bar) -> list[ExecutionResult]:
        """Exit every trade whose stop the bar's close has reached.

        The close is used rather than the low/high: a single one-sided quote
        from the feed can fake an extreme and would sell a healthy position.
        A blocked or failed exit is tried again on the next bar.
        """
        results: list[ExecutionResult] = []
        for trade, stop in self._trades.breached(bar.symbol, bar.close):
            if (trade.strategy_id, trade.symbol) in self._exits_in_flight:
                continue
            logger.warning(
                "execution.stop_loss_hit",
                strategy=trade.strategy_id,
                symbol=trade.symbol,
                stop=str(stop),
                price=str(bar.close),
            )
            is_long = trade.side == Side.BUY
            signal = Signal(
                strategy_id=trade.strategy_id,
                symbol=trade.symbol,
                action=SignalAction.EXIT_LONG if is_long else SignalAction.EXIT_SHORT,
                confidence=1.0,
                target_price=bar.close,
                metadata={"trigger": "stop_loss", "stop": str(stop)},
            )
            results.append(await self.process_signal(signal, reference_price=bar.close))
        return results

    # ---- stops resting at the broker ------------------------------------

    async def _ensure_native_stops(self, symbol: str) -> None:
        """Place the stops that are missing, e.g. after a failed attempt."""
        if not self._connector.native_stops or self._repo is None:
            return
        async with self._lock:
            for trade in self._trades.for_symbol(symbol):
                await self._place_native_stop(trade)

    async def _place_native_stop(self, trade: Trade) -> None:
        key = (trade.strategy_id, trade.symbol)
        stop = self._trades.stop_for(trade)
        if (
            not self._connector.native_stops
            or self._repo is None  # nothing would ever settle its fill
            or (self._dry_run and not self._simulated)
            or stop is None
            or key in self._native_stops
            or key in self._exits_in_flight
        ):
            return
        is_long = trade.side == Side.BUY
        signal = Signal(
            strategy_id=trade.strategy_id,
            symbol=trade.symbol,
            action=SignalAction.EXIT_LONG if is_long else SignalAction.EXIT_SHORT,
            confidence=1.0,
            target_price=stop,
            metadata={"trigger": NATIVE_STOP_TRIGGER, "stop": str(stop)},
        )
        order = Order(
            signal_id=signal.id,
            symbol=trade.symbol,
            side=_signal_side(signal.action),
            order_type=OrderType.STOP,
            quantity=trade.entry_quantity,
            stop_price=stop,
            time_in_force=TimeInForce.GTC,
        )
        await self._safe_insert_signal(signal)
        if not await self._pre_write_order(order):
            return
        self._native_stops[key] = (order, signal)
        try:
            placed = await self._connector.place_order(order)
        except OrderRejectedError as exc:
            # Usually the price is already past the stop: the bar-close check
            # sells in that case.
            logger.error("execution.native_stop_rejected", symbol=trade.symbol, error=str(exc))
            await self._safe_insert_risk_event(
                kind="native_stop_rejected", message=str(exc), context={"symbol": trade.symbol}
            )
            placed = order.model_copy(
                update={"status": OrderStatus.REJECTED, "updated_at": datetime.now(tz=UTC)}
            )
        except ConnectorError as exc:
            # It may or may not have arrived. The poller finds out.
            logger.error("execution.native_stop_failed", symbol=trade.symbol, error=str(exc))
            return
        await self._settle(placed, signal, context="native_stop")
        logger.info(
            "execution.native_stop", symbol=trade.symbol, stop=str(stop), status=placed.status.value
        )

    async def _release_native_stop(self, key: tuple[str, str]) -> bool:
        """Cancel the resting stop so its quantity can be sold another way.

        Settles whatever it had filled. False while it may still be live.
        """
        if key not in self._native_stops:
            return True
        order, signal = self._native_stops[key]
        try:
            if order.broker_order_id is not None:
                await self._connector.cancel_order(order.broker_order_id)
            found = await self._connector.get_order_by_client_id(order.client_order_id)
            if found is not None and not found.is_terminal() and order.broker_order_id is None:
                # Sent, but the answer was lost: only now is its id known.
                await self._connector.cancel_order(str(found.broker_order_id))
                found = await self._connector.get_order_by_client_id(order.client_order_id)
        except ConnectorError as exc:
            logger.error("execution.native_stop_release_failed", symbol=key[1], error=str(exc))
            return False
        if found is None:
            latest = order.model_copy(update={"status": OrderStatus.REJECTED})
        else:
            latest = _with_broker_state(order, found)
        if not latest.is_terminal():
            return False
        return await self._settle(latest, signal, context="native_stop_release")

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

            # Exits close what this strategy opened, not the whole position,
            # which another strategy may share.
            candidate = signal
            exit_key = (signal.strategy_id, signal.symbol)
            if signal.action in ENTRY_ACTIONS:
                if signal.action == SignalAction.ENTER_SHORT and not self._connector.supports_short:
                    return self._drop(signal, "short_not_supported")
                if self._trades.get(signal.strategy_id, signal.symbol) is not None:
                    return self._drop(signal, "already_in_position")
            else:
                if exit_key in self._exits_in_flight:
                    return self._drop(signal, "exit_in_flight")
                exit_qty = self._exit_quantity(signal, positions)
                if exit_qty <= 0:
                    return self._drop(signal, "nothing_to_exit")
                candidate = signal.model_copy(update={"quantity_hint": exit_qty})

            decision = self._risk.check(
                candidate,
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
                self._restore_exit_state(signal)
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
                self._restore_exit_state(signal)
                return ExecutionResult(signal=signal, reason="below_min_notional")

            if exit_key in self._native_stops and signal.action not in ENTRY_ACTIONS:
                if not await self._release_native_stop(exit_key):
                    return self._drop(signal, "native_stop_not_released")
                trade = self._trades.get(*exit_key)
                if trade is None:
                    return self._drop(signal, "closed_by_native_stop")
                order = order.model_copy(
                    update={"quantity": min(order.quantity, trade.entry_quantity)}
                )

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
                self._restore_exit_state(signal)
                return ExecutionResult(
                    signal=signal,
                    order=None,
                    reason="pre_write_failed",
                )

            if self._dry_run and not self._simulated:
                logger.info(
                    "execution.dry_run_order",
                    client_order_id=str(order.client_order_id),
                    symbol=order.symbol,
                    side=order.side.value,
                    qty=str(order.quantity),
                )
                return ExecutionResult(signal=signal, order=order)

            if signal.action not in ENTRY_ACTIONS:
                self._exits_in_flight.add(exit_key)
            try:
                submitted = await self._connector.place_order(order)
            except ConnectorError as exc:
                if self._repo is None:
                    # No ledger, so no poller will ever resolve this order.
                    self._exits_in_flight.discard(exit_key)
                    self._restore_exit_state(signal)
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

            await self._settle(submitted, signal, context="post_submit")
            await self._safe_publish_order(submitted)

            logger.info(
                "execution.submitted",
                client_order_id=str(submitted.client_order_id),
                broker_order_id=submitted.broker_order_id,
                symbol=submitted.symbol,
                status=submitted.status.value,
            )
            return ExecutionResult(signal=signal, order=submitted, submitted=True)

    # ---- fills ----------------------------------------------------------

    async def _settle(self, order: Order, signal: Signal | None, *, context: str) -> bool:
        """Store the broker's latest word on ``order`` and everything it implies.

        Returns False when a fill could not be persisted. Nothing changes in
        memory then, and the order row stays open so the poller retries it.
        """
        native_stop = signal if signal is not None and _is_native_stop(signal) else None
        exit_key = (
            (signal.strategy_id, signal.symbol)
            if signal is not None and signal.action not in ENTRY_ACTIONS and native_stop is None
            else None
        )
        if not order.is_terminal():
            if native_stop is not None:
                key = (native_stop.strategy_id, native_stop.symbol)
                self._native_stops[key] = (order, native_stop)
            if exit_key is not None:
                self._exits_in_flight.add(exit_key)  # also covers a restart
            await self._safe_upsert_order(order, context=context)
            return True

        if order.filled_quantity <= 0:
            # Rejected, cancelled or expired without a fill.
            await self._safe_upsert_order(order, context=context)
            if native_stop is not None:
                self._native_stops.pop((native_stop.strategy_id, native_stop.symbol), None)
            if signal is not None:
                self._sync_strategy_state(signal)
            if exit_key is not None:
                self._exits_in_flight.discard(exit_key)
            return True

        if signal is None:
            logger.warning(
                "execution.fill_without_signal",
                client_order_id=str(order.client_order_id),
                symbol=order.symbol,
            )
            await self._safe_upsert_order(order, context=context)
        else:
            outcome = self._trades.plan(order, signal)
            if self._repo is not None:
                try:
                    await self._repo.record_fill(order, outcome.trades)
                except Exception as exc:
                    logger.error(
                        "execution.record_fill_failed",
                        context=context,
                        client_order_id=str(order.client_order_id),
                        error=str(exc),
                    )
                    return False
            self._trades.commit(outcome)
            if exit_key is not None:
                self._exits_in_flight.discard(exit_key)
            elif native_stop is not None:
                self._native_stops.pop((native_stop.strategy_id, native_stop.symbol), None)
            elif outcome.open_trade is not None:
                self._register_stop(outcome.open_trade, signal)
            self._sync_strategy_state(signal)
            if outcome.closed is not None:
                logger.info(
                    "execution.trade_closed",
                    strategy=outcome.closed.strategy_id,
                    symbol=outcome.closed.symbol,
                    realized_pnl=str(outcome.closed.realized_pnl),
                )
                self._risk.record_trade_result(outcome.closed)

        self._cached_account_at = 0.0  # force refresh on next _get_account
        await self._sync_ledger_position(order.symbol)
        if signal is not None and signal.action in ENTRY_ACTIONS:
            trade = self._trades.get(signal.strategy_id, signal.symbol)
            if trade is not None:
                await self._place_native_stop(trade)
        return True

    async def _signal_for(self, order: Order) -> Signal | None:
        if self._repo is None or order.signal_id is None:
            return None
        try:
            return await self._repo.get_signal(order.signal_id)
        except Exception as exc:
            logger.warning("execution.signal_fetch_failed", error=str(exc))
            return None

    async def _sync_ledger_position(self, symbol: str) -> None:
        """Copy the broker position now instead of waiting for the reconciler."""
        if self._repo is None:
            return
        try:
            for position in await self._connector.get_positions():
                if position.symbol == symbol and not position.is_flat:
                    await self._repo.upsert_position(position)
                    return
            await self._repo.close_position(symbol)
        except Exception as exc:
            logger.warning("execution.position_sync_failed", symbol=symbol, error=str(exc))

    def _register_stop(self, trade: Trade, entry: Signal | None) -> None:
        if entry is not None and entry.stop_loss is not None:
            self._trades.set_stop(trade, entry.stop_loss)
        else:
            logger.warning(
                "execution.trade_without_stop",
                strategy=trade.strategy_id,
                symbol=trade.symbol,
            )

    def _exit_quantity(self, signal: Signal, positions: list[Position]) -> Decimal:
        held = next((p.quantity for p in positions if p.symbol == signal.symbol), Decimal("0"))
        closes_long = signal.action == SignalAction.EXIT_LONG
        closable = max(held if closes_long else -held, Decimal("0"))

        trade = self._trades.get(signal.strategy_id, signal.symbol)
        if trade is None:
            # Positions older than trade recording have no owner: any strategy
            # may close them. Otherwise they belong to another strategy.
            return Decimal("0") if self._trades.for_symbol(signal.symbol) else closable
        if (trade.side == Side.BUY) != closes_long:
            return Decimal("0")
        if held == self._trades.net_quantity(signal.symbol):
            return trade.entry_quantity
        # The broker holds something else (e.g. a manual trade): never sell more
        # than there is.
        return min(trade.entry_quantity, closable)

    def _sync_strategy_state(self, signal: Signal) -> None:
        """Set the strategy's side to that of its open trade, or flat."""
        trade = self._trades.get(signal.strategy_id, signal.symbol)
        for strategy in self._strategies:
            if strategy.context.strategy_id == signal.strategy_id:
                strategy.acknowledge_fill(signal.symbol, trade.side if trade else None)

    def _restore_exit_state(self, signal: Signal) -> None:
        """Strategies go flat when they emit an exit. Undo it if none was sent,
        or the position would never be closed."""
        if signal.action not in ENTRY_ACTIONS:
            self._sync_strategy_state(signal)

    def _drop(self, signal: Signal, reason: str) -> ExecutionResult:
        logger.info(
            "execution.signal_dropped",
            symbol=signal.symbol,
            strategy=signal.strategy_id,
            action=signal.action.value,
            reason=reason,
        )
        self._sync_strategy_state(signal)
        return ExecutionResult(signal=signal, rejected=True, reason=reason)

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


def _is_native_stop(signal: Signal) -> bool:
    return signal.metadata.get("trigger") == NATIVE_STOP_TRIGGER


def _with_broker_state(order: Order, broker: Order) -> Order:
    """The ledger's order, updated with the broker's view of it."""
    return order.model_copy(
        update={
            "broker_order_id": broker.broker_order_id,
            "status": broker.status,
            "filled_quantity": broker.filled_quantity,
            "average_fill_price": broker.average_fill_price,
            "submitted_at": broker.submitted_at or order.submitted_at,
            "filled_at": broker.filled_at,
            "updated_at": datetime.now(tz=UTC),
        }
    )


# Touch reference types to keep linters quiet in this file.
_ = (AccountSnapshot, datetime, timezone, Any)
