"""OHLCV aggregator.

Takes a stream of :class:`Quote` objects and produces OHLCV :class:`Bar`
objects, one per ``bucket_seconds`` window per symbol. Logic is
deliberately boring — tested deterministic behaviour beats cleverness:

* ``open`` = first tick's mid in the bucket.
* ``high`` / ``low`` = max / min mid within the bucket.
* ``close`` = last tick's mid.
* ``volume`` = count of ticks (we don't have trade volume from the public
  feed; good enough for momentum/volatility features).

Quotes arriving out of order *within* a bucket are folded in correctly;
quotes arriving *late* (for a bucket already flushed) are dropped with a
warning so the downstream feature calculators don't see duplicates.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from decimal import Decimal

    from models import Quote

logger = structlog.get_logger(__name__)


# ---------------------------------------------------------------------------
# Bar
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class Bar:
    symbol: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    bucket_start: datetime
    bucket_end: datetime


# ---------------------------------------------------------------------------
# Aggregator
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _WorkingBar:
    open_price: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    ticks: int
    bucket_start: datetime


class OHLCVAggregator:
    """One-bucket lookahead aggregator.

    Holds at most one open bucket per symbol; emits the finalised bar when
    a quote arrives for a later bucket. Call :meth:`flush` to force-close
    all open buckets (useful at shutdown).
    """

    def __init__(self, *, bucket_seconds: int = 60) -> None:
        if bucket_seconds <= 0:
            raise ValueError("bucket_seconds must be positive")
        self._bucket = timedelta(seconds=bucket_seconds)
        self._open: dict[str, _WorkingBar] = {}

    @property
    def bucket_seconds(self) -> int:
        return int(self._bucket.total_seconds())

    def _bucket_start(self, ts: datetime) -> datetime:
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        seconds = int(ts.timestamp())
        window = self.bucket_seconds
        return datetime.fromtimestamp(
            seconds - (seconds % window), tz=UTC
        )

    def ingest(self, quote: Quote) -> list[Bar]:
        """Feed one quote, return any bars that just finalised."""
        bucket = self._bucket_start(quote.timestamp)
        working = self._open.get(quote.symbol)
        mid = quote.mid

        emitted: list[Bar] = []

        if working is None:
            self._open[quote.symbol] = _WorkingBar(
                open_price=mid, high=mid, low=mid, close=mid,
                ticks=1, bucket_start=bucket,
            )
            return emitted

        if bucket == working.bucket_start:
            working.high = max(working.high, mid)
            working.low = min(working.low, mid)
            working.close = mid
            working.ticks += 1
            return emitted

        if bucket < working.bucket_start:
            logger.warning(
                "aggregator.late_quote_dropped",
                symbol=quote.symbol,
                quote_ts=quote.timestamp.isoformat(),
                current_bucket=working.bucket_start.isoformat(),
            )
            return emitted

        # New bucket — emit old, start new.
        emitted.append(self._finalise(quote.symbol, working))
        self._open[quote.symbol] = _WorkingBar(
            open_price=mid, high=mid, low=mid, close=mid,
            ticks=1, bucket_start=bucket,
        )
        return emitted

    def flush(self) -> list[Bar]:
        """Force-close every open bucket."""
        bars = [self._finalise(sym, wb) for sym, wb in self._open.items()]
        self._open.clear()
        return bars

    def _finalise(self, symbol: str, wb: _WorkingBar) -> Bar:
        return Bar(
            symbol=symbol,
            open=wb.open_price,
            high=wb.high,
            low=wb.low,
            close=wb.close,
            volume=wb.ticks,
            bucket_start=wb.bucket_start,
            bucket_end=wb.bucket_start + self._bucket,
        )
