from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import structlog

from config import Settings

from ai_research._http import JSONHTTPClient, ResearchHTTPError
from ai_research.models import NewsHeadline, SourceType
from ai_research.source_policy import classify_source

logger = structlog.get_logger(__name__)


class NewsWatcher:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._http = JSONHTTPClient(
            timeout_seconds=settings.ai_research.request_timeout_seconds
        )

    async def headlines_for_symbol(self, symbol: str, *, limit: int = 10) -> tuple[NewsHeadline, ...]:
        logger.info(
            "ai.news.scan.started",
            provider=self._settings.ai_research.news_provider,
            symbol=symbol.upper(),
            limit=limit,
        )
        provider = self._settings.ai_research.news_provider.lower()
        if provider == "alpaca":
            return await self._alpaca_news(symbol=symbol, limit=limit)
        if provider == "external":
            return await self._external_news(symbol=symbol, limit=limit)
        raise ResearchHTTPError(f"unsupported news provider: {provider}")

    async def _alpaca_news(self, *, symbol: str, limit: int) -> tuple[NewsHeadline, ...]:
        api_key = self._settings.alpaca_api_key.get_secret_value()
        api_secret = self._settings.alpaca_api_secret.get_secret_value()
        if not api_key or not api_secret:
            raise ResearchHTTPError("Alpaca API credentials missing for news scan")
        headers = {
            "APCA-API-KEY-ID": api_key,
            "APCA-API-SECRET-KEY": api_secret,
        }
        payload = await self._http.get_json(
            "https://data.alpaca.markets/v1beta1/news",
            params={"symbols": symbol.upper(), "limit": limit, "sort": "desc"},
            headers=headers,
        )
        items = payload.get("news", []) if isinstance(payload, dict) else []
        headlines: list[NewsHeadline] = []
        for item in items:
            url = item.get("url")
            source = str(item.get("source") or item.get("author") or "alpaca")
            source_type = classify_source(source=source, url=url)
            headlines.append(
                NewsHeadline(
                    symbol=symbol.upper(),
                    headline=str(item.get("headline") or item.get("summary") or "").strip(),
                    source=source,
                    timestamp=_parse_timestamp(item.get("created_at")),
                    related_symbols=tuple(
                        str(value).upper() for value in item.get("symbols", []) if value
                    ),
                    url=url,
                    source_type=source_type,
                    verified=source_type == SourceType.OFFICIAL,
                    verification_method=(
                        "official_domain"
                        if source_type == SourceType.OFFICIAL
                        else "alpaca_news_provider"
                    ),
                )
            )
        return tuple(headlines)

    async def _external_news(self, *, symbol: str, limit: int) -> tuple[NewsHeadline, ...]:
        raise ResearchHTTPError(
            f"external news provider interface not configured for {symbol.upper()} "
            f"(requested limit={limit})"
        )


def _parse_timestamp(value: Any) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    text = str(value).replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return datetime.now(timezone.utc)
