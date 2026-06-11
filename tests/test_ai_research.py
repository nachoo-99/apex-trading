from __future__ import annotations

from datetime import UTC, datetime

import pytest

from ai_research.catalyst_engine import CatalystEngine
from ai_research.models import AIAnalystResult, NewsHeadline, SourceEvidence, SourceType
from ai_research.source_policy import (
    PolicyDecision,
    classify_source,
    discard_forbidden_headlines,
    evaluate_policy,
)
from config.settings import Settings


def _settings() -> Settings:
    return Settings()


def _now() -> datetime:
    return datetime.now(UTC)


def _market_source() -> SourceEvidence:
    return SourceEvidence(
        label="market data",
        source_type=SourceType.MARKET_DATA,
        source_url="https://data.alpaca.markets/v2/stocks/AAPL/trades/latest",
        verified=True,
        verification_method="market_data_quote",
        timestamp=_now(),
    )


def _official_source() -> SourceEvidence:
    return SourceEvidence(
        label="SEC 8-K",
        source_type=SourceType.OFFICIAL,
        source_url="https://www.sec.gov/Archives/example.htm",
        verified=True,
        verification_method="sec_edgar_recent_filing",
        timestamp=_now(),
    )


class _StubAnalyst:
    def __init__(self, action: str) -> None:
        self._action = action

    async def analyze(self, *, symbol: str, context: dict[str, object]) -> AIAnalystResult:
        return AIAnalystResult(
            symbol=symbol,
            catalyst_score=82,
            bias="bullish",
            confidence=0.81,
            expected_volatility="medium",
            key_reasons=("verified context",),
            risk_flags=(),
            suggested_action=self._action,
            reason=None,
        )


@pytest.mark.asyncio
async def test_unverified_secondary_news_forces_no_trade() -> None:
    engine = CatalystEngine(_settings())
    engine._analyst = _StubAnalyst("small_buy")
    headline = NewsHeadline(
        symbol="AAPL",
        headline="AAPL earnings beat expected after leak",
        source="Benzinga",
        timestamp=_now(),
        url="https://www.benzinga.com/news/example",
        source_type=SourceType.SECONDARY,
        verified=False,
        verification_method="provider_unverified",
    )
    policy = evaluate_policy(
        headlines=(headline,),
        sources=(_market_source(),),
        verified_secondary=False,
        official_match=None,
    )
    result = await engine._analysis_from_policy(
        symbol="AAPL",
        context={},
        policy=policy,
        sources=(_market_source(),),
    )
    assert result.suggested_action == "no_trade"
    assert result.reason == "unverified_secondary_source"


@pytest.mark.asyncio
async def test_sec_confirmed_source_can_generate_watch_or_small_buy() -> None:
    engine = CatalystEngine(_settings())
    engine._analyst = _StubAnalyst("watch")
    policy = PolicyDecision(
        actionable_allowed=True,
        verified=True,
        reason=None,
        official_source=_official_source(),
    )
    result = await engine._analysis_from_policy(
        symbol="INTC",
        context={"policy": {"verified": True}},
        policy=policy,
        sources=(_official_source(), _market_source()),
    )
    assert result.suggested_action in {"watch", "small_buy"}


@pytest.mark.asyncio
async def test_market_data_without_news_can_generate_technical_analysis() -> None:
    engine = CatalystEngine(_settings())
    engine._analyst = _StubAnalyst("small_buy")
    policy = evaluate_policy(
        headlines=(),
        sources=(_market_source(),),
        verified_secondary=False,
        official_match=None,
    )
    result = await engine._analysis_from_policy(
        symbol="MSFT",
        context={"market_context": {"price": "100"}},
        policy=policy,
        sources=(_market_source(),),
    )
    assert result.suggested_action == "small_buy"


def test_forbidden_source_is_discarded() -> None:
    headline = NewsHeadline(
        symbol="TSLA",
        headline="TSLA moon rumor",
        source="social",
        timestamp=_now(),
        url="https://x.com/example/status/1",
        source_type=classify_source(source="social", url="https://x.com/example/status/1"),
        verified=False,
        verification_method="provider_unverified",
    )
    filtered = discard_forbidden_headlines((headline,))
    assert headline.source_type == SourceType.FORBIDDEN
    assert filtered == ()


# ---------------------------------------------------------------------------
# HTTP error redaction — API keys must never reach the logs
# ---------------------------------------------------------------------------


def test_http_error_redacts_credential_query_params() -> None:
    from ai_research._http import _redact

    url = "https://financialmodelingprep.com/stable/quote?symbol=QQQ&apikey=SECRET123"
    assert "SECRET123" not in _redact(url)
    assert "apikey=[REDACTED]" in _redact(url)
    # Other credential shapes too; non-secret params survive.
    redacted = _redact("https://x.test/a?token=t0k3n&api_key=k&symbol=SPY")
    assert "t0k3n" not in redacted and "api_key=[REDACTED]" in redacted
    assert "symbol=SPY" in redacted
