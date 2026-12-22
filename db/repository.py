"""Async repository — the one place SQL lives.

Every other module talks to Postgres exclusively through
:class:`Repository`. That gives us:

* A single audit point for query shapes.
* Trivial swap-out in tests (pass a ``FakeRepository`` implementing the same
  methods).
* Idempotent upserts for orders / fills so the reconciler can replay broker
  data without double-booking.

The module imports ``asyncpg`` lazily so the repository class itself is
importable in environments without the DB driver installed (e.g. docs
builds, unit-test runs that use an in-memory fake).
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import structlog

from models import (
    Fill,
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
    TradeStatus,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from uuid import UUID

    from config import PostgresConfig

logger = structlog.get_logger(__name__)


class RepositoryError(Exception):
    """Raised when the repository cannot fulfil a request."""


# ---------------------------------------------------------------------------
# Pool lifecycle
# ---------------------------------------------------------------------------


async def build_pool(cfg: PostgresConfig) -> Any:
    """Build an :class:`asyncpg.Pool` sized to ``cfg.pool_min``/``pool_max``.

    Statement timeout is enforced server-side so a pathological query can't
    hang the event loop.
    """
    try:
        import asyncpg  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover
        raise RepositoryError("asyncpg not installed") from exc

    pool = await asyncpg.create_pool(
        dsn=cfg.dsn(),
        min_size=cfg.pool_min,
        max_size=cfg.pool_max,
        command_timeout=cfg.statement_timeout_ms / 1000,
        server_settings={
            "application_name": "apex-trading",
            "statement_timeout": str(cfg.statement_timeout_ms),
        },
    )
    logger.info(
        "db.pool_ready",
        host=cfg.host,
        db=cfg.db,
        pool_min=cfg.pool_min,
        pool_max=cfg.pool_max,
    )
    return pool


async def close_pool(pool: Any) -> None:
    if pool is None:
        return
    await pool.close()
    logger.info("db.pool_closed")


# ---------------------------------------------------------------------------
# Repository
# ---------------------------------------------------------------------------


class Repository:
    """Typed async DAO over the APEX schema."""

    def __init__(self, pool: Any) -> None:
        self._pool = pool

    @asynccontextmanager
    async def _conn(self) -> AsyncIterator[Any]:
        if self._pool is None:
            raise RepositoryError("pool is not initialised")
        async with self._pool.acquire() as connection:
            yield connection

    # ---- signals --------------------------------------------------------

    async def insert_signal(self, signal: Signal) -> None:
        sql = """
        INSERT INTO signals (
            id, strategy_id, symbol, action, confidence,
            target_price, stop_loss, take_profit, quantity_hint,
            features, regime, metadata, generated_at
        )
        VALUES ($1,$2,$3,$4::signal_action,$5,$6,$7,$8,$9,$10::jsonb,
                $11::market_regime,$12::jsonb,$13)
        ON CONFLICT (id) DO NOTHING
        """
        async with self._conn() as conn:
            await conn.execute(
                sql,
                signal.id,
                signal.strategy_id,
                signal.symbol,
                signal.action.value,
                float(signal.confidence),
                signal.target_price,
                signal.stop_loss,
                signal.take_profit,
                signal.quantity_hint,
                json.dumps(signal.features),
                signal.regime.value,
                json.dumps(signal.metadata),
                signal.generated_at,
            )

    async def get_signal(self, signal_id: UUID) -> Signal | None:
        async with self._conn() as conn:
            row = await conn.fetchrow("SELECT * FROM signals WHERE id = $1", signal_id)
        return _row_to_signal(row) if row else None

    # ---- orders ---------------------------------------------------------

    async def upsert_order(self, order: Order) -> None:
        """Idempotent by ``client_order_id`` (fault-tolerance rule 3)."""
        async with self._conn() as conn:
            await self._write_order(conn, order)

    async def record_fill(self, order: Order, trades: list[Trade]) -> None:
        """Store a filled order and the trades it opened or closed, atomically.

        Either everything lands or nothing does, so the fill poller can retry
        a failed write while the order row is still open.
        """
        async with self._conn() as conn, conn.transaction():
            await self._write_order(conn, order)
            for trade in trades:
                await self._write_trade(conn, trade)

    @staticmethod
    async def _write_order(conn: Any, order: Order) -> None:
        sql = """
        INSERT INTO orders (
            id, client_order_id, broker_order_id, signal_id,
            symbol, side, order_type, quantity, limit_price, stop_price,
            time_in_force, status, filled_quantity, average_fill_price,
            submitted_at, filled_at, created_at, updated_at
        )
        VALUES (
            $1, $2, $3, $4,
            $5, $6::order_side, $7::order_type, $8, $9, $10,
            $11::time_in_force, $12::order_status, $13, $14,
            $15, $16, $17, $18
        )
        ON CONFLICT (client_order_id) DO UPDATE SET
            broker_order_id    = EXCLUDED.broker_order_id,
            status             = EXCLUDED.status,
            filled_quantity    = EXCLUDED.filled_quantity,
            average_fill_price = EXCLUDED.average_fill_price,
            submitted_at       = COALESCE(orders.submitted_at, EXCLUDED.submitted_at),
            filled_at          = EXCLUDED.filled_at,
            updated_at         = EXCLUDED.updated_at
        """
        await conn.execute(
            sql,
            order.id,
            order.client_order_id,
            order.broker_order_id,
            order.signal_id,
            order.symbol,
            order.side.value,
            order.order_type.value,
            order.quantity,
            order.limit_price,
            order.stop_price,
            order.time_in_force.value,
            order.status.value,
            order.filled_quantity,
            order.average_fill_price,
            order.submitted_at,
            order.filled_at,
            order.created_at,
            order.updated_at,
        )

    async def get_order_by_client_id(self, client_order_id: UUID) -> Order | None:
        sql = "SELECT * FROM orders WHERE client_order_id = $1"
        async with self._conn() as conn:
            row = await conn.fetchrow(sql, client_order_id)
        return _row_to_order(row) if row else None

    async def get_open_orders(self) -> list[Order]:
        sql = """
        SELECT * FROM orders
         WHERE status IN ('pending','submitted','partially_filled')
         ORDER BY created_at
        """
        async with self._conn() as conn:
            rows = await conn.fetch(sql)
        return [_row_to_order(r) for r in rows]

    async def get_simulated_fills(self) -> list[Order]:
        """Every order filled by the dry-run simulator, oldest first."""
        sql = """
        SELECT * FROM orders
         WHERE broker_order_id LIKE 'dry-%' AND filled_quantity > 0
         ORDER BY filled_at, created_at
        """
        async with self._conn() as conn:
            rows = await conn.fetch(sql)
        return [_row_to_order(r) for r in rows]

    # ---- fills ----------------------------------------------------------

    async def insert_fill(self, fill: Fill) -> None:
        sql = """
        INSERT INTO fills (
            id, order_id, client_order_id, broker_fill_id,
            symbol, side, quantity, price, commission, filled_at
        )
        VALUES ($1,$2,$3,$4,$5,$6::order_side,$7,$8,$9,$10)
        ON CONFLICT (broker_fill_id, filled_at) DO NOTHING
        """
        async with self._conn() as conn:
            await conn.execute(
                sql,
                fill.id,
                fill.order_id,
                fill.client_order_id,
                fill.broker_fill_id,
                fill.symbol,
                fill.side.value,
                fill.quantity,
                fill.price,
                fill.commission,
                fill.filled_at,
            )

    # ---- positions ------------------------------------------------------

    async def upsert_position(self, position: Position) -> None:
        sql = """
        INSERT INTO positions (
            symbol, quantity, average_entry_price, current_price,
            unrealized_pnl, realized_pnl, opened_at, updated_at
        )
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8)
        ON CONFLICT (symbol) DO UPDATE SET
            quantity            = EXCLUDED.quantity,
            average_entry_price = EXCLUDED.average_entry_price,
            current_price       = EXCLUDED.current_price,
            unrealized_pnl      = EXCLUDED.unrealized_pnl,
            realized_pnl        = EXCLUDED.realized_pnl,
            updated_at          = EXCLUDED.updated_at
        """
        async with self._conn() as conn:
            await conn.execute(
                sql,
                position.symbol,
                position.quantity,
                position.average_entry_price,
                position.current_price,
                position.unrealized_pnl,
                position.realized_pnl,
                position.opened_at,
                datetime.now(tz=UTC),
            )

    async def close_position(self, symbol: str) -> None:
        sql = "DELETE FROM positions WHERE symbol = $1"
        async with self._conn() as conn:
            await conn.execute(sql, symbol)

    async def get_open_positions(self) -> list[Position]:
        sql = "SELECT * FROM positions WHERE quantity <> 0"
        async with self._conn() as conn:
            rows = await conn.fetch(sql)
        return [_row_to_position(r) for r in rows]

    # ---- trades ---------------------------------------------------------

    async def upsert_trade(self, trade: Trade) -> None:
        async with self._conn() as conn:
            await self._write_trade(conn, trade)

    @staticmethod
    async def _write_trade(conn: Any, trade: Trade) -> None:
        sql = """
        INSERT INTO trades (
            id, signal_id, strategy_id, symbol, side,
            entry_price, entry_quantity, entry_order_id, entry_time,
            exit_price, exit_order_id, exit_time,
            realized_pnl, commission, status, features
        )
        VALUES ($1,$2,$3,$4,$5::order_side,$6,$7,$8,$9,
                $10,$11,$12,$13,$14,$15::trade_status,$16::jsonb)
        ON CONFLICT (id) DO UPDATE SET
            entry_quantity = EXCLUDED.entry_quantity,
            exit_price     = EXCLUDED.exit_price,
            exit_order_id  = EXCLUDED.exit_order_id,
            exit_time      = EXCLUDED.exit_time,
            realized_pnl   = EXCLUDED.realized_pnl,
            commission     = EXCLUDED.commission,
            status         = EXCLUDED.status,
            features       = EXCLUDED.features
        """
        await conn.execute(
            sql,
            trade.id,
            trade.signal_id,
            trade.strategy_id,
            trade.symbol,
            trade.side.value,
            trade.entry_price,
            trade.entry_quantity,
            trade.entry_order_id,
            trade.entry_time,
            trade.exit_price,
            trade.exit_order_id,
            trade.exit_time,
            trade.realized_pnl,
            trade.commission,
            trade.status.value,
            json.dumps(trade.features),
        )

    async def get_open_trades(self, *, simulated: bool) -> list[Trade]:
        """Open trades of the simulator, or of the real broker, never both."""
        sql = """
        SELECT t.* FROM trades t
          JOIN orders o ON o.id = t.entry_order_id
         WHERE t.status = 'open'
           AND (COALESCE(o.broker_order_id, '') LIKE 'dry-%') = $1
         ORDER BY t.entry_time
        """
        async with self._conn() as conn:
            rows = await conn.fetch(sql, simulated)
        return [_row_to_trade(r) for r in rows]

    async def count_closed_trades(self, strategy_id: str) -> int:
        sql = (
            "SELECT COUNT(*) FROM trades WHERE strategy_id = $1 AND status = 'closed'"
        )
        async with self._conn() as conn:
            return int(await conn.fetchval(sql, strategy_id))

    # ---- market data (hypertable) --------------------------------------

    async def insert_bar(self, bar: Any) -> None:
        """Insert one OHLCV bar. Idempotent on (symbol, ts)."""
        sql = """
        INSERT INTO market_data (symbol, ts, open, high, low, close, volume, source)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
        ON CONFLICT (symbol, ts) DO UPDATE SET
            open   = EXCLUDED.open,
            high   = EXCLUDED.high,
            low    = EXCLUDED.low,
            close  = EXCLUDED.close,
            volume = EXCLUDED.volume
        """
        async with self._conn() as conn:
            await conn.execute(
                sql,
                bar.symbol,
                bar.bucket_start,
                bar.open,
                bar.high,
                bar.low,
                bar.close,
                Decimal(bar.volume),
                "aggregator",
            )

    async def recent_bars(self, symbol: str, limit: int) -> list[dict[str, Any]]:
        sql = """
        SELECT ts, open, high, low, close, volume
          FROM market_data
         WHERE symbol = $1
         ORDER BY ts DESC
         LIMIT $2
        """
        async with self._conn() as conn:
            rows = await conn.fetch(sql, symbol, limit)
        # Oldest-first for feature calculators.
        return [dict(r) for r in reversed(rows)]

    async def closed_trades_for_learning(
        self, strategy_id: str, limit: int = 5000
    ) -> list[dict[str, Any]]:
        sql = """
        SELECT features, realized_pnl, entry_time, exit_time
          FROM trades
         WHERE strategy_id = $1
           AND status = 'closed'
           AND realized_pnl IS NOT NULL
         ORDER BY exit_time DESC
         LIMIT $2
        """
        async with self._conn() as conn:
            rows = await conn.fetch(sql, strategy_id, limit)
        return [dict(r) for r in rows]

    async def insert_model_version(
        self,
        *,
        strategy_id: str,
        version: str,
        oos_accuracy: float | None,
        sample_count: int,
        hyperparameters: dict[str, Any],
        feature_importance: dict[str, float],
        artifact_path: str | None,
        activate: bool,
    ) -> None:
        sql = """
        INSERT INTO model_versions (
            strategy_id, version, oos_accuracy, sample_count,
            hyperparameters, feature_importance, artifact_path, is_active
        )
        VALUES ($1, $2, $3, $4, $5::jsonb, $6::jsonb, $7, $8)
        ON CONFLICT (strategy_id, version) DO UPDATE SET
            oos_accuracy       = EXCLUDED.oos_accuracy,
            sample_count       = EXCLUDED.sample_count,
            hyperparameters    = EXCLUDED.hyperparameters,
            feature_importance = EXCLUDED.feature_importance,
            artifact_path      = EXCLUDED.artifact_path,
            is_active          = EXCLUDED.is_active
        """
        async with self._conn() as conn, conn.transaction():
            if activate:
                await conn.execute(
                    "UPDATE model_versions SET is_active = FALSE WHERE strategy_id = $1",
                    strategy_id,
                )
            await conn.execute(
                sql,
                strategy_id,
                version,
                oos_accuracy,
                sample_count,
                json.dumps(hyperparameters),
                json.dumps(feature_importance),
                artifact_path,
                activate,
            )

    # ---- risk events (audit) -------------------------------------------

    async def insert_risk_event(
        self,
        *,
        kind: str,
        message: str,
        rule: str | None = None,
        reason: str | None = None,
        context: dict[str, str] | None = None,
    ) -> None:
        sql = """
        INSERT INTO risk_events (kind, rule, reason, message, context)
        VALUES ($1, $2, $3, $4, $5::jsonb)
        """
        async with self._conn() as conn:
            await conn.execute(
                sql, kind, rule, reason, message, json.dumps(context or {})
            )


# ---------------------------------------------------------------------------
# Row → model converters
# ---------------------------------------------------------------------------


def _row_to_order(row: Any) -> Order:
    return Order(
        id=row["id"],
        client_order_id=row["client_order_id"],
        broker_order_id=row["broker_order_id"],
        signal_id=row["signal_id"],
        symbol=row["symbol"],
        side=Side(row["side"]),
        order_type=OrderType(row["order_type"]),
        quantity=_to_decimal(row["quantity"]),
        limit_price=_opt_decimal(row["limit_price"]),
        stop_price=_opt_decimal(row["stop_price"]),
        time_in_force=TimeInForce(row["time_in_force"]),
        status=OrderStatus(row["status"]),
        filled_quantity=_to_decimal(row["filled_quantity"]),
        average_fill_price=_opt_decimal(row["average_fill_price"]),
        submitted_at=row["submitted_at"],
        filled_at=row["filled_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_to_position(row: Any) -> Position:
    return Position(
        symbol=row["symbol"],
        quantity=_to_decimal(row["quantity"]),
        average_entry_price=_to_decimal(row["average_entry_price"]),
        current_price=_to_decimal(row["current_price"]),
        unrealized_pnl=_to_decimal(row["unrealized_pnl"]),
        realized_pnl=_to_decimal(row["realized_pnl"]),
        opened_at=row["opened_at"],
    )


def _row_to_signal(row: Any) -> Signal:
    return Signal(
        id=row["id"],
        strategy_id=row["strategy_id"],
        symbol=row["symbol"],
        action=SignalAction(row["action"]),
        confidence=row["confidence"],
        target_price=_opt_decimal(row["target_price"]),
        stop_loss=_opt_decimal(row["stop_loss"]),
        take_profit=_opt_decimal(row["take_profit"]),
        quantity_hint=_opt_decimal(row["quantity_hint"]),
        features=_json_dict(row["features"]),
        regime=MarketRegime(row["regime"]),
        metadata=_json_dict(row["metadata"]),
        generated_at=row["generated_at"],
    )


def _row_to_trade(row: Any) -> Trade:
    return Trade(
        id=row["id"],
        signal_id=row["signal_id"],
        strategy_id=row["strategy_id"],
        symbol=row["symbol"],
        side=Side(row["side"]),
        entry_price=_to_decimal(row["entry_price"]),
        entry_quantity=_to_decimal(row["entry_quantity"]),
        entry_order_id=row["entry_order_id"],
        entry_time=row["entry_time"],
        exit_price=_opt_decimal(row["exit_price"]),
        exit_order_id=row["exit_order_id"],
        exit_time=row["exit_time"],
        realized_pnl=_opt_decimal(row["realized_pnl"]),
        commission=_to_decimal(row["commission"]),
        status=TradeStatus(row["status"]),
        features=_json_dict(row["features"]),
    )


def _json_dict(value: Any) -> dict[str, Any]:
    """asyncpg returns JSONB as text unless a codec is registered."""
    return json.loads(value) if isinstance(value, str) else dict(value or {})


def _to_decimal(value: Any) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _opt_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    return _to_decimal(value)

