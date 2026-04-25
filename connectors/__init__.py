"""Broker connectors.

Public surface exports everything the rest of the app consumes, plus a
:func:`build_connector` factory that reads ``config.broker.primary`` and
returns the right :class:`BrokerConnector` instance.
"""

from __future__ import annotations

from config import Settings, get_settings
from connectors.base import (
    AuthenticationError,
    BrokerConnector,
    ConnectorCircuitBreaker,
    ConnectorCircuitState,
    ConnectorError,
    ConnectorRegistration,
    DuplicateOrderError,
    MarketDataError,
    OrderRejectedError,
    RateLimitedError,
    RetryPolicy,
)


def build_connector(settings: Settings | None = None) -> BrokerConnector:
    """Return the configured primary connector.

    Imports are deferred so that missing optional SDKs (ccxt, iol-py) don't
    break startup when only Alpaca is wired up.
    """
    cfg = settings or get_settings()
    primary = cfg.broker.primary.lower()

    if primary == "alpaca":
        from connectors.alpaca import AlpacaConnector

        return AlpacaConnector(settings=cfg)
    if primary == "binance":
        from connectors.binance import BinanceConnector

        return BinanceConnector()
    if primary == "iol":
        from connectors.iol import IOLConnector

        return IOLConnector()
    raise ConnectorError(f"Unknown broker.primary: {primary!r}")


__all__ = [
    "AuthenticationError",
    "BrokerConnector",
    "ConnectorCircuitBreaker",
    "ConnectorCircuitState",
    "ConnectorError",
    "ConnectorRegistration",
    "DuplicateOrderError",
    "MarketDataError",
    "OrderRejectedError",
    "RateLimitedError",
    "RetryPolicy",
    "build_connector",
]
