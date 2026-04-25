"""News + sentiment pipeline.

Polls a small set of RSS feeds, extracts headlines, scores them with a
lexicon-based sentiment model, and publishes the result to the
``stream:news`` Redis stream. Strategies subscribe to that stream and
the sentiment strategy (Phase 3) consumes it to adjust confidence or
gate entries.

Dependencies are optional — ``feedparser`` and ``nltk.vader`` are both
imported lazily. When either is missing, the feed degrades gracefully
to the built-in micro-lexicon and a simple ``urllib`` fetcher.
"""

from news.feed import NewsFeed, NewsItem, SentimentScore, score_headline

__all__ = ["NewsFeed", "NewsItem", "SentimentScore", "score_headline"]
