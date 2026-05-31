"""InvertirOnline (IOL) connector (Phase 2 stub).

IOL exposes REST only (no WebSocket), so the Phase 2 implementation will
synthesise a ``stream_prices`` async iterator by polling
``GET /api/v2/Cotizaciones/{mercado}/{simbolo}`` at
``broker.iol.polling_interval_seconds``.

For now this stub keeps the connector factory type-safe.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from connectors.base import BrokerConnector, ConnectorError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence
    from uuid import UUID

    from models import AccountSnapshot, Order, Position, Quote


class IOLConnector(BrokerConnector):
    """InvertirOnline AR-equities connector — not yet implemented."""

    name = "iol"

    def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        super().__init__()
        raise ConnectorError(
            "IOLConnector is scheduled for Phase 2 — use 'alpaca' for now"
        )

    async def connect(self) -> None:  # pragma: no cover
        raise NotImplementedError

    async def disconnect(self) -> None:  # pragma: no cover
        raise NotImplementedError

    async def place_order(self, order: Order) -> Order:  # pragma: no cover
        raise NotImplementedError

    async def cancel_order(self, broker_order_id: str) -> bool:  # pragma: no cover
        raise NotImplementedError

    async def get_positions(self) -> list[Position]:  # pragma: no cover
        raise NotImplementedError

    async def get_equity(self) -> AccountSnapshot:  # pragma: no cover
        raise NotImplementedError

    def stream_prices(self, symbols: Sequence[str]) -> AsyncIterator[Quote]:  # pragma: no cover
        raise NotImplementedError

    async def get_order_by_client_id(self, client_order_id: UUID) -> Order | None:  # pragma: no cover
        return None
