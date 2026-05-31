from __future__ import annotations

from datetime import UTC
from decimal import Decimal
from typing import TYPE_CHECKING

from ai_research._http import JSONHTTPClient, ResearchHTTPError
from ai_research.models import MarketContextSnapshot, SourceEvidence, SourceType

if TYPE_CHECKING:
    from config import Settings

_SECTOR_PROXY_MAP: dict[str, tuple[str, str]] = {
    "technology": ("XLK", "bullish"),
    "consumer cyclical": ("XLY", "bullish"),
    "consumer defensive": ("XLP", "neutral"),
    "financial services": ("XLF", "neutral"),
    "healthcare": ("XLV", "neutral"),
    "industrials": ("XLI", "neutral"),
    "energy": ("XLE", "bullish"),
    "basic materials": ("XLB", "neutral"),
    "communication services": ("XLC", "neutral"),
    "real estate": ("XLRE", "bearish"),
    "utilities": ("XLU", "neutral"),
}


class MarketContextWatcher:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._http = JSONHTTPClient(
            timeout_seconds=settings.ai_research.request_timeout_seconds
        )

    async def snapshot_for_symbol(self, symbol: str) -> MarketContextSnapshot:
        api_key = self._settings.ai_research.fmp_api_key.get_secret_value()
        if not api_key:
            raise ResearchHTTPError("FMP_API_KEY missing")
        quote = await self._fetch_quote(symbol, api_key)
        sector = await self._fetch_sector(symbol, api_key)
        sector_symbol, sector_momentum = await self._detect_sector_momentum(sector, api_key)
        previous_close = _decimal_or_none(
            quote.get("previousClose") or quote.get("price") or quote.get("open")
        )
        premarket_price = _decimal_or_none(quote.get("preMarketPrice") or quote.get("price"))
        premarket_gap_pct = None
        if previous_close not in (None, Decimal("0")) and premarket_price is not None:
            premarket_gap_pct = ((premarket_price - previous_close) / previous_close) * Decimal("100")
        return MarketContextSnapshot(
            symbol=symbol.upper(),
            price=_decimal_or_none(quote.get("price")),
            change_pct=_decimal_or_none(quote.get("changesPercentage")),
            volume=_decimal_or_none(quote.get("volume")),
            premarket_gap_pct=premarket_gap_pct,
            sector=sector,
            sector_momentum=sector_momentum,
            sector_reference_symbol=sector_symbol,
            evidences=(
                SourceEvidence(
                    label="FMP quote snapshot",
                    source_type=SourceType.MARKET_DATA,
                    source_url=f"https://financialmodelingprep.com/stable/quote?symbol={symbol.upper()}",
                    verified=True,
                    verification_method="market_data_quote",
                    timestamp=_utcnow(),
                ),
            ),
        )

    async def _fetch_quote(self, symbol: str, api_key: str) -> dict[str, object]:
        payload = await self._http.get_json(
            "https://financialmodelingprep.com/stable/quote",
            params={"symbol": symbol.upper(), "apikey": api_key},
        )
        if not isinstance(payload, list) or not payload:
            raise ResearchHTTPError(f"quote unavailable for {symbol.upper()}")
        return payload[0]

    async def _fetch_sector(self, symbol: str, api_key: str) -> str | None:
        payload = await self._http.get_json(
            "https://financialmodelingprep.com/stable/profile",
            params={"symbol": symbol.upper(), "apikey": api_key},
        )
        if not isinstance(payload, list) or not payload:
            return None
        raw_sector = payload[0].get("sector")
        return str(raw_sector).strip() if raw_sector else None

    async def _detect_sector_momentum(
        self,
        sector: str | None,
        api_key: str,
    ) -> tuple[str | None, str]:
        if not sector:
            return None, "unknown"
        proxy_symbol, default_bias = _SECTOR_PROXY_MAP.get(sector.lower(), (None, "unknown"))
        if proxy_symbol is None:
            return None, "unknown"
        try:
            quote = await self._fetch_quote(proxy_symbol, api_key)
        except ResearchHTTPError:
            return proxy_symbol, default_bias
        change_pct = _decimal_or_none(quote.get("changesPercentage"))
        if change_pct is None:
            return proxy_symbol, default_bias
        if change_pct >= Decimal("1.0"):
            return proxy_symbol, "bullish"
        if change_pct <= Decimal("-1.0"):
            return proxy_symbol, "bearish"
        return proxy_symbol, "neutral"


def _decimal_or_none(value: object) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


def _utcnow():
    from datetime import datetime

    return datetime.now(UTC)
