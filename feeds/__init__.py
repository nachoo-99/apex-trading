"""Market data feeds.

Two building blocks:

* :class:`MarketDataFeed` — consumes the connector's :meth:`stream_prices`
  and republishes quotes onto the ``market_data`` Redis stream.
* :class:`OHLCVAggregator` — stateless-per-symbol rolling OHLCV builder
  keyed on a time bucket (default 1 minute). Emits a :class:`Bar` the
  moment the bucket rolls.

The aggregator is split from the feed so tests can drive it with a list of
quotes instead of a live connector.
"""

from feeds.aggregator import Bar, OHLCVAggregator
from feeds.market_feed import MarketDataFeed

__all__ = ["Bar", "MarketDataFeed", "OHLCVAggregator"]
