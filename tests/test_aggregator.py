"""OHLCV aggregator tests — the deterministic kind."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from feeds.aggregator import OHLCVAggregator
from models import Quote


def _q(sym: str, bid: str, ask: str, ts: datetime) -> Quote:
    return Quote(symbol=sym, bid=Decimal(bid), ask=Decimal(ask), timestamp=ts)


def _minute(m: int, s: int = 0) -> datetime:
    return datetime(2026, 4, 22, 9, m, s, tzinfo=timezone.utc)


def test_first_quote_opens_bucket_no_emit() -> None:
    agg = OHLCVAggregator(bucket_seconds=60)
    bars = agg.ingest(_q("AAPL", "100.00", "100.02", _minute(30)))
    assert bars == []


def test_quote_in_same_bucket_updates_hl() -> None:
    agg = OHLCVAggregator(bucket_seconds=60)
    agg.ingest(_q("AAPL", "100.00", "100.02", _minute(30, 0)))
    agg.ingest(_q("AAPL", "101.00", "101.02", _minute(30, 15)))
    agg.ingest(_q("AAPL", "99.50", "99.52", _minute(30, 45)))
    bars = agg.flush()
    assert len(bars) == 1
    bar = bars[0]
    assert bar.open == Decimal("100.01")
    assert bar.high == Decimal("101.01")
    assert bar.low == Decimal("99.51")
    assert bar.close == Decimal("99.51")
    assert bar.volume == 3


def test_next_bucket_emits_previous() -> None:
    agg = OHLCVAggregator(bucket_seconds=60)
    agg.ingest(_q("AAPL", "100.00", "100.02", _minute(30)))
    bars = agg.ingest(_q("AAPL", "101.00", "101.02", _minute(31, 5)))
    assert len(bars) == 1
    assert bars[0].close == Decimal("100.01")
    assert bars[0].bucket_start == _minute(30)


def test_late_quote_is_dropped() -> None:
    agg = OHLCVAggregator(bucket_seconds=60)
    agg.ingest(_q("AAPL", "100.00", "100.02", _minute(31, 0)))
    bars = agg.ingest(_q("AAPL", "98.00", "98.02", _minute(30, 30)))
    assert bars == []
    flushed = agg.flush()
    assert flushed[0].low == Decimal("100.01")  # the late quote never entered


def test_multiple_symbols_independent() -> None:
    agg = OHLCVAggregator(bucket_seconds=60)
    agg.ingest(_q("AAPL", "100", "100.02", _minute(30)))
    agg.ingest(_q("MSFT", "420", "420.02", _minute(30)))
    bars = agg.flush()
    assert {b.symbol for b in bars} == {"AAPL", "MSFT"}


def test_invalid_bucket_seconds_raises() -> None:
    with pytest.raises(ValueError):
        OHLCVAggregator(bucket_seconds=0)
