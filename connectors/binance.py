"""Binance connector (Phase 2 stub).

The full crypto integration is scheduled for Phase 2. This stub exists so
that ``config/settings.yaml`` can reference ``broker.primary: binance`` in
dry-run mode and the factory will raise a clean, typed error rather than an
``ImportError``.

When Phase 2 lands, replace the stubs with an implementation that follows
the same idempotency + retry + breaker patterns as
:class:`connectors.alpaca.AlpacaConnector`. ``ccxt.async_support`` is the
current recommendation for a single transport covering spot and futures.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from connectors.base import BrokerConnector, ConnectorError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Sequence
    from uuid import UUID

    from models import AccountSnapshot, Order, Position, Quote


class BinanceConnector(BrokerConnector):
    """Crypto broker connector — not yet implemented."""

    name = "binance"

    def __init__(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        super().__init__()
        raise ConnectorError(
            "BinanceConnector is scheduled for Phase 2 — use 'alpaca' for now"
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
