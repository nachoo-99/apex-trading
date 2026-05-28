from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, timedelta
from typing import TYPE_CHECKING

import structlog

from ai_research._http import JSONHTTPClient, ResearchHTTPError
from ai_research.models import EarningsEvent, SourceEvidence, SourceType

if TYPE_CHECKING:
    from config import Settings

logger = structlog.get_logger(__name__)


@dataclass(slots=True, frozen=True)
class EarningsBuckets:
    today: tuple[EarningsEvent, ...]
    tomorrow: tuple[EarningsEvent, ...]
    week: tuple[EarningsEvent, ...]


class EarningsWatcher:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._http = JSONHTTPClient(
            timeout_seconds=settings.ai_research.request_timeout_seconds
        )

    async def scan_window(
        self,
        *,
        start_date: date,
        end_date: date,
        symbol: str | None = None,
    ) -> tuple[EarningsEvent, ...]:
        logger.info(
            "ai.earnings.scan.started",
            provider=self._settings.ai_research.earnings_provider,
            start_date=start_date.isoformat(),
            end_date=end_date.isoformat(),
            symbol=symbol,
        )
        provider = self._settings.ai_research.earnings_provider.lower()
        if provider != "fmp":
            raise ResearchHTTPError(f"unsupported earnings provider: {provider}")
        return await self._scan_fmp(start_date=start_date, end_date=end_date, symbol=symbol)

    async def buckets(self, *, reference_date: date | None = None) -> EarningsBuckets:
        ref = reference_date or date.today()
        week = await self.scan_window(start_date=ref, end_date=ref + timedelta(days=6))
        return EarningsBuckets(
            today=tuple(item for item in week if item.report_date == ref),
            tomorrow=tuple(item for item in week if item.report_date == ref + timedelta(days=1)),
            week=week,
        )

    async def _scan_fmp(
        self,
        *,
        start_date: date,
        end_date: date,
        symbol: str | None,
    ) -> tuple[EarningsEvent, ...]:
        api_key = self._settings.ai_research.fmp_api_key.get_secret_value()
        if not api_key:
            raise ResearchHTTPError("FMP_API_KEY missing")
        params = {
            "from": start_date.isoformat(),
            "to": end_date.isoformat(),
            "apikey": api_key,
        }
        if symbol:
            params["symbol"] = symbol.upper()
        payload = await self._http.get_json(
            "https://financialmodelingprep.com/stable/earnings-calendar",
            params=params,
        )
        events: list[EarningsEvent] = []
        for item in payload if isinstance(payload, list) else []:
            event = EarningsEvent.from_fmp(item, source="fmp")
            if event is None or not event.symbol:
                continue
            events.append(
                EarningsEvent(
                    symbol=event.symbol,
                    report_date=event.report_date,
                    when=event.when,
                    source=event.source,
                    eps_estimate=event.eps_estimate,
                    eps_actual=event.eps_actual,
                    revenue_estimate=event.revenue_estimate,
                    revenue_actual=event.revenue_actual,
                    fiscal_date_ending=event.fiscal_date_ending,
                    evidences=(
                        SourceEvidence(
                            label="FMP earnings calendar",
                            source_type=SourceType.SECONDARY,
                            source_url="https://financialmodelingprep.com/stable/earnings-calendar",
                            verified=False,
                            verification_method="provider_calendar",
                            timestamp=datetime_for_date(event.report_date),
                        ),
                    ),
                )
            )
        events.sort(key=lambda item: (item.report_date, item.symbol))
        return tuple(events)


def datetime_for_date(value: date):
    from datetime import datetime

    return datetime(value.year, value.month, value.day, tzinfo=UTC)
