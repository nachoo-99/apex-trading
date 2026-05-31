"""Simulate ``python main.py --mode paper`` without hitting the broker.

Substitutes a tiny in-memory stub for :class:`AlpacaConnector` so we can
validate that the exact boot banner required by the APEX spec is emitted
end-to-end in an offline environment.

Run with::

    python scripts/boot_sim.py
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

# Make the repo importable when run from any cwd.
REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from typing import TYPE_CHECKING

import connectors  # noqa: E402
from connectors.base import BrokerConnector  # noqa: E402
from models import AccountSnapshot, Order, Position, Quote  # noqa: E402

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence
    from uuid import UUID


class _StubAlpaca(BrokerConnector):
    name = "alpaca"

    def __init__(self) -> None:
        super().__init__()

    async def connect(self) -> None:
        self._connected = True

    async def disconnect(self) -> None:
        self._connected = False

    async def place_order(self, order: Order) -> Order:  # pragma: no cover
        return order

    async def cancel_order(self, broker_order_id: str) -> bool:  # pragma: no cover
        return True

    async def get_positions(self) -> list[Position]:
        return []

    async def get_equity(self) -> AccountSnapshot:
        return AccountSnapshot(
            equity=Decimal("100000"),
            cash=Decimal("100000"),
            buying_power=Decimal("100000"),
            portfolio_value=Decimal("100000"),
            high_water_mark=Decimal("100000"),
            as_of=datetime.now(tz=UTC),
        )

    def stream_prices(self, symbols: Sequence[str]) -> AsyncIterator[Quote]:  # pragma: no cover
        raise NotImplementedError

    async def get_order_by_client_id(self, client_order_id: UUID) -> Order | None:
        return None


# Patch the connector factory before importing main.py's run().
connectors.build_connector = lambda settings=None: _StubAlpaca()  # type: ignore[assignment]


import main  # noqa: E402
from config import get_settings  # noqa: E402


async def _shutdown_after(stop: asyncio.Event, delay: float) -> None:
    await asyncio.sleep(delay)
    stop.set()


async def _simulate() -> int:
    import argparse as _ap

    settings = get_settings()
    args = _ap.Namespace(mode="paper", config=None, no_api=True, no_bus=True)

    # Fire a shutdown shortly after the banner prints.
    original_install = main._install_signal_handlers  # type: ignore[attr-defined]

    def _no_signals(event: asyncio.Event) -> None:
        asyncio.create_task(_shutdown_after(event, 0.5))

    main._install_signal_handlers = _no_signals  # type: ignore[attr-defined]
    try:
        return await main.run(settings, args)
    finally:
        main._install_signal_handlers = original_install  # type: ignore[attr-defined]


if __name__ == "__main__":
    sys.exit(asyncio.run(_simulate()))
