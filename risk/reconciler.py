"""Position reconciler.

Startup and periodic drift detection — fault-tolerance rule 2 ("startup
recovery"): when the process restarts, the ledger in Postgres may be stale
or missing fills that the broker already accepted. The reconciler is the
single source of truth mapping **broker state → local ledger**.

Responsibilities
----------------
* :meth:`sync_on_startup` — mandatory boot step. Pulls positions + open
  orders from the broker, diffs against the DB snapshot, emits a
  :class:`DriftReport`, and returns the reconciled set. The orchestrator
  *must* await this before the strategy pipeline is allowed to run.
* :meth:`run` — periodic loop (default 60 s per ``monitoring.reconciler
  _interval_seconds``) that trips the global breaker on material drift.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Protocol

import structlog

from risk.circuit_breaker import (
    RiskCircuitBreaker,
    RiskTripReason,
    get_circuit_breaker,
)

if TYPE_CHECKING:
    from connectors import BrokerConnector
    from models import Position

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Ledger protocol
# ---------------------------------------------------------------------------


class _LedgerSnapshot(Protocol):
    """Minimal contract the reconciler needs from the persistence layer.

    The real implementation lives in :mod:`db.repository`; the protocol keeps
    the reconciler testable without dragging in asyncpg.
    """

    async def get_open_positions(self) -> list[Position]: ...

    async def upsert_position(self, position: Position) -> None: ...

    async def close_position(self, symbol: str) -> None: ...


# ---------------------------------------------------------------------------
# Drift report
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class DriftReport:
    """Diff of broker vs ledger at a point in time."""

    checked_at: datetime
    only_in_broker: tuple[str, ...] = ()
    only_in_ledger: tuple[str, ...] = ()
    quantity_mismatches: tuple[tuple[str, Decimal, Decimal], ...] = ()
    details: dict[str, str] = field(default_factory=dict)

    @property
    def is_clean(self) -> bool:
        return not (
            self.only_in_broker or self.only_in_ledger or self.quantity_mismatches
        )

    @property
    def total_drift(self) -> int:
        return (
            len(self.only_in_broker)
            + len(self.only_in_ledger)
            + len(self.quantity_mismatches)
        )


# ---------------------------------------------------------------------------
# Reconciler
# ---------------------------------------------------------------------------


class PositionReconciler:
    """Broker ↔ ledger reconciliation loop."""

    def __init__(
        self,
        connector: BrokerConnector,
        ledger: _LedgerSnapshot | None,
        *,
        interval_seconds: float = 60.0,
        drift_alert_usd: Decimal = Decimal("10"),
        breaker: RiskCircuitBreaker | None = None,
        drift_grace_seconds: float = 90.0,
    ) -> None:
        self._connector = connector
        self._ledger = ledger
        self._interval = interval_seconds
        self._drift_alert_usd = drift_alert_usd
        self._breaker = breaker or get_circuit_breaker()
        self._task: asyncio.Task[None] | None = None
        self._last_report: DriftReport | None = None
        self._drift_grace_seconds = drift_grace_seconds
        # Maps a frozenset of drifting symbols → when drift was first seen.
        self._drift_first_seen: dict[frozenset[str], datetime] = {}

    # ---- startup --------------------------------------------------------

    async def sync_on_startup(self) -> DriftReport:
        """Mandatory boot step — returns a DriftReport.

        The orchestrator logs ``[INFO] Reconciler: positions synced (N open)``
        using :attr:`DriftReport.only_in_broker` union with ledger positions.
        """
        broker_positions = await self._connector.get_positions()
        ledger_positions = (
            await self._ledger.get_open_positions() if self._ledger else []
        )
        report = self._diff(broker_positions, ledger_positions)
        self._last_report = report

        # Broker is truth on startup — reconcile ledger to match.
        if self._ledger:
            await self._apply_broker_truth(broker_positions, ledger_positions)

        logger.info(
            "reconciler.startup_synced",
            broker_count=len(broker_positions),
            ledger_count=len(ledger_positions),
            drift=report.total_drift,
        )
        return report

    def open_count(self) -> int:
        """Convenience accessor for the boot-sequence log line."""
        if self._last_report is None:
            return 0
        # After a clean sync, broker and ledger agree; if we diverged the
        # count reported is broker's truth.
        return len(self._last_report.only_in_broker) + max(
            0,
            # ledger-only positions are "phantom" and will be closed — don't
            # inflate the open count with those.
            0,
        ) + self._count_matched_positions()

    def _count_matched_positions(self) -> int:
        # placeholder if needed in future; for now we trust _last_report
        # metadata stored via details
        if self._last_report is None:
            return 0
        return int(self._last_report.details.get("matched", "0"))

    # ---- periodic loop --------------------------------------------------

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(self._run_loop(), name="reconciler")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._task
        self._task = None

    async def _run_loop(self) -> None:
        log = logger.bind(task="reconciler")
        log.info("reconciler.started", interval_s=self._interval)
        try:
            while True:
                await asyncio.sleep(self._interval)
                try:
                    await self._tick()
                except Exception as exc:
                    log.error("reconciler.tick_failed", error=str(exc))
        except asyncio.CancelledError:
            log.info("reconciler.stopped")
            raise

    async def _tick(self) -> None:
        if self._ledger is None:
            # Nothing to compare against. Without this, every open position
            # would look like drift and trip the breaker when the DB is down.
            return
        broker_positions = await self._connector.get_positions()
        ledger_positions = await self._ledger.get_open_positions()
        report = self._diff(broker_positions, ledger_positions)
        self._last_report = report

        if report.is_clean:
            self._drift_first_seen.clear()
            logger.debug("reconciler.clean")
            return

        drift_usd = self._drift_usd(report, broker_positions, ledger_positions)
        logger.warning(
            "reconciler.drift",
            only_broker=report.only_in_broker,
            only_ledger=report.only_in_ledger,
            mismatches=len(report.quantity_mismatches),
            drift_usd=str(drift_usd),
        )

        if drift_usd >= self._drift_alert_usd:
            # Auto-heal: sync ledger to broker truth (same as startup logic).
            # This covers the normal case where a fill updated the broker
            # position but the execution engine didn't update the ledger.
            # Only trip the breaker if the heal itself fails.
            if self._ledger:
                try:
                    await self._apply_broker_truth(broker_positions, ledger_positions)
                    logger.info(
                        "reconciler.auto_healed",
                        drift_usd=str(drift_usd),
                        only_broker=report.only_in_broker,
                        only_ledger=report.only_in_ledger,
                    )
                    self._drift_first_seen.clear()
                    return
                except Exception as exc:
                    logger.error("reconciler.auto_heal_failed", error=str(exc))
                    # Fall through to trip the breaker — ledger is in an
                    # unknown state and human intervention is required.

            logger.error(
                "reconciler.drift_breaker_tripping",
                drift_usd=str(drift_usd),
                threshold_usd=str(self._drift_alert_usd),
            )
            self._breaker.trip_nowait(
                RiskTripReason.RECONCILER_DRIFT,
                f"position drift of ${drift_usd} exceeds alert threshold",
                details={"drift_usd": str(drift_usd)},
            )

    # ---- helpers --------------------------------------------------------

    def _diff(
        self,
        broker: list[Position],
        ledger: list[Position],
    ) -> DriftReport:
        broker_map = {p.symbol: p for p in broker if not p.is_flat}
        ledger_map = {p.symbol: p for p in ledger if not p.is_flat}

        only_broker = tuple(sorted(broker_map.keys() - ledger_map.keys()))
        only_ledger = tuple(sorted(ledger_map.keys() - broker_map.keys()))

        mismatches: list[tuple[str, Decimal, Decimal]] = []
        for symbol in sorted(broker_map.keys() & ledger_map.keys()):
            b_qty = broker_map[symbol].quantity
            l_qty = ledger_map[symbol].quantity
            if b_qty != l_qty:
                mismatches.append((symbol, b_qty, l_qty))

        matched = len(broker_map.keys() & ledger_map.keys()) - len(mismatches)
        return DriftReport(
            checked_at=datetime.now(tz=UTC),
            only_in_broker=only_broker,
            only_in_ledger=only_ledger,
            quantity_mismatches=tuple(mismatches),
            details={"matched": str(max(matched, 0))},
        )

    def _drift_usd(
        self,
        report: DriftReport,
        broker: list[Position],
        ledger: list[Position],
    ) -> Decimal:
        usd = Decimal("0")
        broker_map = {p.symbol: p for p in broker}
        ledger_map = {p.symbol: p for p in ledger}
        for symbol in report.only_in_broker:
            p = broker_map[symbol]
            usd += abs(p.quantity) * p.current_price
        for symbol in report.only_in_ledger:
            p = ledger_map[symbol]
            usd += abs(p.quantity) * p.current_price
        for symbol, b_qty, l_qty in report.quantity_mismatches:
            price = broker_map[symbol].current_price
            usd += abs(b_qty - l_qty) * price
        return usd

    async def _apply_broker_truth(
        self,
        broker: list[Position],
        ledger: list[Position],
    ) -> None:
        """On startup, make the ledger match the broker."""
        assert self._ledger is not None
        broker_map = {p.symbol: p for p in broker if not p.is_flat}
        ledger_map = {p.symbol: p for p in ledger if not p.is_flat}

        for symbol, p in broker_map.items():
            if ledger_map.get(symbol) != p:
                await self._ledger.upsert_position(p)

        for symbol in ledger_map.keys() - broker_map.keys():
            await self._ledger.close_position(symbol)
