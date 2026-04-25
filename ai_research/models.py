from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any


def _decimal_or_none(value: Any) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value))
    except Exception:
        return None


class SourceType(StrEnum):
    OFFICIAL = "OFFICIAL"
    MARKET_DATA = "MARKET_DATA"
    SECONDARY = "SECONDARY"
    FORBIDDEN = "FORBIDDEN"


@dataclass(slots=True, frozen=True)
class SourceEvidence:
    label: str
    source_type: SourceType
    source_url: str | None
    verified: bool
    verification_method: str
    timestamp: datetime

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "source_type": self.source_type.value,
            "source_url": self.source_url,
            "verified": self.verified,
            "verification_method": self.verification_method,
            "timestamp": self.timestamp.isoformat(),
        }


@dataclass(slots=True, frozen=True)
class EarningsEvent:
    symbol: str
    report_date: date
    when: str
    source: str
    eps_estimate: Decimal | None = None
    eps_actual: Decimal | None = None
    revenue_estimate: Decimal | None = None
    revenue_actual: Decimal | None = None
    fiscal_date_ending: date | None = None
    evidences: tuple[SourceEvidence, ...] = field(default_factory=tuple)

    @property
    def earnings_surprise(self) -> Decimal | None:
        if self.eps_estimate in (None, Decimal("0")) or self.eps_actual is None:
            return None
        return self.eps_actual - self.eps_estimate

    @classmethod
    def from_fmp(cls, payload: dict[str, Any], *, source: str) -> "EarningsEvent | None":
        raw_date = payload.get("date") or payload.get("reportedDate")
        if not raw_date:
            return None
        try:
            report_date = date.fromisoformat(str(raw_date)[:10])
        except ValueError:
            return None

        fiscal_end = payload.get("fiscalDateEnding")
        fiscal_date_ending = None
        if fiscal_end:
            try:
                fiscal_date_ending = date.fromisoformat(str(fiscal_end)[:10])
            except ValueError:
                fiscal_date_ending = None

        return cls(
            symbol=str(payload.get("symbol", "")).upper(),
            report_date=report_date,
            when=str(payload.get("time") or payload.get("when") or "unknown"),
            source=source,
            eps_estimate=_decimal_or_none(
                payload.get("epsEstimated") or payload.get("epsEstimate")
            ),
            eps_actual=_decimal_or_none(payload.get("eps") or payload.get("epsActual")),
            revenue_estimate=_decimal_or_none(payload.get("revenueEstimated")),
            revenue_actual=_decimal_or_none(payload.get("revenue")),
            fiscal_date_ending=fiscal_date_ending,
        )


@dataclass(slots=True, frozen=True)
class NewsHeadline:
    symbol: str
    headline: str
    source: str
    timestamp: datetime
    related_symbols: tuple[str, ...] = field(default_factory=tuple)
    url: str | None = None
    source_type: SourceType = SourceType.SECONDARY
    verified: bool = False
    verification_method: str = "provider_unverified"

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "headline": self.headline,
            "source": self.source,
            "timestamp": self.timestamp.isoformat(),
            "related_symbols": list(self.related_symbols),
            "url": self.url,
            "source_type": self.source_type.value,
            "verified": self.verified,
            "verification_method": self.verification_method,
        }


@dataclass(slots=True, frozen=True)
class MarketContextSnapshot:
    symbol: str
    price: Decimal | None
    change_pct: Decimal | None
    volume: Decimal | None
    premarket_gap_pct: Decimal | None
    sector: str | None
    sector_momentum: str
    sector_reference_symbol: str | None
    evidences: tuple[SourceEvidence, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "price": str(self.price) if self.price is not None else None,
            "change_pct": str(self.change_pct) if self.change_pct is not None else None,
            "volume": str(self.volume) if self.volume is not None else None,
            "premarket_gap_pct": (
                str(self.premarket_gap_pct) if self.premarket_gap_pct is not None else None
            ),
            "sector": self.sector,
            "sector_momentum": self.sector_momentum,
            "sector_reference_symbol": self.sector_reference_symbol,
            "sources": [item.as_dict() for item in self.evidences],
        }


@dataclass(slots=True, frozen=True)
class FundamentalSnapshot:
    symbol: str
    eps_estimate: Decimal | None = None
    eps_actual: Decimal | None = None
    revenue_estimate: Decimal | None = None
    revenue_actual: Decimal | None = None
    earnings_surprise: Decimal | None = None
    source: str = "unknown"
    evidences: tuple[SourceEvidence, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "eps_estimate": str(self.eps_estimate) if self.eps_estimate is not None else None,
            "eps_actual": str(self.eps_actual) if self.eps_actual is not None else None,
            "revenue_estimate": (
                str(self.revenue_estimate) if self.revenue_estimate is not None else None
            ),
            "revenue_actual": (
                str(self.revenue_actual) if self.revenue_actual is not None else None
            ),
            "earnings_surprise": (
                str(self.earnings_surprise) if self.earnings_surprise is not None else None
            ),
            "source": self.source,
            "sources": [item.as_dict() for item in self.evidences],
        }


@dataclass(slots=True, frozen=True)
class AIAnalystResult:
    symbol: str
    catalyst_score: int
    bias: str
    confidence: float
    expected_volatility: str
    key_reasons: tuple[str, ...]
    risk_flags: tuple[str, ...]
    suggested_action: str
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "catalyst_score": self.catalyst_score,
            "bias": self.bias,
            "confidence": self.confidence,
            "expected_volatility": self.expected_volatility,
            "key_reasons": list(self.key_reasons),
            "risk_flags": list(self.risk_flags),
            "suggested_action": self.suggested_action,
            "reason": self.reason,
        }


@dataclass(slots=True, frozen=True)
class CatalystReport:
    symbol: str
    generated_at: datetime
    earnings: EarningsEvent | None
    news: tuple[NewsHeadline, ...]
    market_context: MarketContextSnapshot | None
    fundamentals: FundamentalSnapshot | None
    analysis: AIAnalystResult
    sources: tuple[SourceEvidence, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "generated_at": self.generated_at.isoformat(),
            "earnings": None if self.earnings is None else {
                "symbol": self.earnings.symbol,
                "report_date": self.earnings.report_date.isoformat(),
                "when": self.earnings.when,
                "source": self.earnings.source,
                "eps_estimate": (
                    str(self.earnings.eps_estimate) if self.earnings.eps_estimate is not None else None
                ),
                "eps_actual": (
                    str(self.earnings.eps_actual) if self.earnings.eps_actual is not None else None
                ),
                "revenue_estimate": (
                    str(self.earnings.revenue_estimate)
                    if self.earnings.revenue_estimate is not None
                    else None
                ),
                "revenue_actual": (
                    str(self.earnings.revenue_actual)
                    if self.earnings.revenue_actual is not None
                    else None
                ),
                "earnings_surprise": (
                    str(self.earnings.earnings_surprise)
                    if self.earnings.earnings_surprise is not None
                    else None
                ),
                "sources": [item.as_dict() for item in self.earnings.evidences],
            },
            "news": [item.as_dict() for item in self.news],
            "market_context": (
                None if self.market_context is None else self.market_context.as_dict()
            ),
            "fundamentals": (
                None if self.fundamentals is None else self.fundamentals.as_dict()
            ),
            "analysis": self.analysis.as_dict(),
            "sources": [item.as_dict() for item in self.sources],
        }
