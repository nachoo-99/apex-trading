"""Market data feed.

Glue between :meth:`BrokerConnector.stream_prices` and the streaming bus.

Responsibilities
----------------
* Iterate the connector's quote stream in a background task.
* Publish raw quotes to ``market_data`` (low-volume deployments) or keep
  them in memory and only push bars — configurable via
  ``publish_quotes``.
* Feed an :class:`OHLCVAggregator` and publish closed bars to
  ``market_data``.
* Optionally persist bars to Postgres via :class:`db.Repository`.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Protocol

import structlog

from feeds.aggregator import Bar, OHLCVAggregator

if TYPE_CHECKING:
    from collections.abc import Sequence

    from connectors import BrokerConnector
    from models import Quote
    from streaming import StreamProducer

logger = structlog.get_logger(__name__)


class _Persister(Protocol):
    """Minimum repository surface the feed uses — simplifies tests."""

    async def insert_bar(self, bar: Bar) -> None: ...


class MarketDataFeed:
    def __init__(
        self,
        connector: BrokerConnector,
        symbols: Sequence[str],
        producer: StreamProducer,
        *,
        bucket_seconds: int = 60,
        publish_quotes: bool = False,
        persister: _Persister | None = None,
    ) -> None:
        if not symbols:
            raise ValueError("symbols must be non-empty")
        self._connector = connector
        self._symbols = list(symbols)
        self._producer = producer
        self._aggregator = OHLCVAggregator(bucket_seconds=bucket_seconds)
        self._publish_quotes = publish_quotes
        self._persister = persister
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    @property
    def symbols(self) -> list[str]:
        return list(self._symbols)

    def start(self) -> asyncio.Task[None]:
        if self._task and not self._task.done():
            return self._task
        self._task = asyncio.create_task(self._run(), name="market-feed")
        return self._task

    async def stop(self) -> None:
        self._stop.set()
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._task
        # Flush trailing bars so we don't drop partial windows at shutdown.
        for bar in self._aggregator.flush():
            await self._emit(bar)
        self._task = None

    async def _run(self) -> None:
        log = logger.bind(symbols=self._symbols)
        log.info("feed.started", bucket_s=self._aggregator.bucket_seconds)
        try:
            stream = self._connector.stream_prices(self._symbols)
            async for quote in stream:
                if self._stop.is_set():
                    break
                await self._handle_quote(quote)
        except asyncio.CancelledError:
            log.info("feed.cancelled")
            raise
        except Exception as exc:
            log.error("feed.crashed", error=str(exc))
            raise

    async def _handle_quote(self, quote: Quote) -> None:
        if self._publish_quotes:
            await self._producer.publish("quote", quote)
        for bar in self._aggregator.ingest(quote):
            await self._emit(bar)

    async def _emit(self, bar: Bar) -> None:
        # Publish bar as 'raw' JSON payload — no pydantic model needed since
        # the consumers (strategies, HMM) take plain dicts.
        await self._producer.publish(
            "raw",
            {
                "symbol": bar.symbol,
                "open": str(bar.open),
                "high": str(bar.high),
                "low": str(bar.low),
                "close": str(bar.close),
                "volume": bar.volume,
                "bucket_start": bar.bucket_start.isoformat(),
                "bucket_end": bar.bucket_end.isoformat(),
            },
        )
        if self._persister is not None:
            try:
                await self._persister.insert_bar(bar)
            except Exception as exc:
                logger.warning("feed.persist_failed", error=str(exc))
