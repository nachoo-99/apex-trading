from __future__ import annotations

from datetime import UTC, date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from ai_research._http import JSONHTTPClient, ResearchHTTPError
from ai_research.models import EarningsEvent, FundamentalSnapshot, SourceEvidence, SourceType

if TYPE_CHECKING:
    from config import Settings


class FundamentalsWatcher:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._http = JSONHTTPClient(
            timeout_seconds=settings.ai_research.request_timeout_seconds
        )

    async def snapshot_for_symbol(
        self,
        symbol: str,
        *,
        earnings_event: EarningsEvent | None = None,
    ) -> FundamentalSnapshot | None:
        api_key = self._settings.ai_research.fmp_api_key.get_secret_value()
        if not api_key:
            raise ResearchHTTPError("FMP_API_KEY missing")

        if earnings_event is not None:
            surprise = earnings_event.earnings_surprise
            return FundamentalSnapshot(
                symbol=symbol.upper(),
                eps_estimate=earnings_event.eps_estimate,
                eps_actual=earnings_event.eps_actual,
                revenue_estimate=earnings_event.revenue_estimate,
                revenue_actual=earnings_event.revenue_actual,
                earnings_surprise=surprise,
                source=earnings_event.source,
                evidences=earnings_event.evidences,
            )

        history = await self._http.get_json(
            f"https://financialmodelingprep.com/api/v3/earnings-surprises/{symbol.upper()}",
            params={"apikey": api_key},
        )
        if isinstance(history, list) and history:
            latest = history[0]
            return FundamentalSnapshot(
                symbol=symbol.upper(),
                eps_estimate=_decimal_or_none(latest.get("estimatedEarning")),
                eps_actual=_decimal_or_none(latest.get("actualEarningResult")),
                revenue_estimate=None,
                revenue_actual=None,
                earnings_surprise=_decimal_or_none(latest.get("earningsSurprise")),
                source="fmp",
                evidences=(
                    SourceEvidence(
                        label="FMP earnings surprise",
                        source_type=SourceType.SECONDARY,
                        source_url=f"https://financialmodelingprep.com/api/v3/earnings-surprises/{symbol.upper()}",
                        verified=False,
                        verification_method="provider_surprise_history",
                        timestamp=_utcnow(),
                    ),
                ),
            )

        calendar = await self._http.get_json(
            "https://financialmodelingprep.com/stable/earnings-calendar",
            params={
                "symbol": symbol.upper(),
                "from": (date.today() - timedelta(days=90)).isoformat(),
                "to": (date.today() + timedelta(days=30)).isoformat(),
                "apikey": api_key,
            },
        )
        if not isinstance(calendar, list) or not calendar:
            return None
        latest_item = calendar[0]
        eps_estimate = _decimal_or_none(
            latest_item.get("epsEstimated") or latest_item.get("epsEstimate")
        )
        eps_actual = _decimal_or_none(latest_item.get("eps") or latest_item.get("epsActual"))
        surprise = None
        if eps_estimate not in (None, Decimal("0")) and eps_actual is not None:
            surprise = eps_actual - eps_estimate
        return FundamentalSnapshot(
            symbol=symbol.upper(),
            eps_estimate=eps_estimate,
            eps_actual=eps_actual,
            revenue_estimate=_decimal_or_none(latest_item.get("revenueEstimated")),
            revenue_actual=_decimal_or_none(latest_item.get("revenue")),
            earnings_surprise=surprise,
            source="fmp",
            evidences=(
                SourceEvidence(
                    label="FMP earnings calendar",
                    source_type=SourceType.SECONDARY,
                    source_url="https://financialmodelingprep.com/stable/earnings-calendar",
                    verified=False,
                    verification_method="provider_calendar",
                    timestamp=_utcnow(),
                ),
            ),
        )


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
