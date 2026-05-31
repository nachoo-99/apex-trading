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


def build_connector(
    settings: Settings | None = None,
    *,
    mode: str | None = None,
) -> BrokerConnector:
    """Return the configured connector.

    When ``settings.dry_run`` is set (env ``DRY_RUN=1``) or ``mode`` is
    ``"dry-run"``, a credential-free :class:`DryRunConnector` is returned so
    the system boots and simulates fills without any broker keys. Otherwise
    the configured ``broker.primary`` connector is built.

    Imports are deferred so that missing optional SDKs (ccxt, iol-py) don't
    break startup when only Alpaca is wired up.
    """
    cfg = settings or get_settings()

    if cfg.dry_run or mode == "dry-run":
        from connectors.dry_run import DryRunConnector

        return DryRunConnector()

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


def __getattr__(name: str) -> object:
    # Lazy export so importing the package never pulls the connector in
    # unless asked — keeps the deferred-import contract intact.
    if name == "DryRunConnector":
        from connectors.dry_run import DryRunConnector

        return DryRunConnector
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
