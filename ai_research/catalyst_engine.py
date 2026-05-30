from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

import structlog

from ai_research.ai_analyst import AIAnalyst
from ai_research.earnings_watcher import EarningsBuckets, EarningsWatcher
from ai_research.fundamentals import FundamentalsWatcher
from ai_research.market_context import MarketContextWatcher
from ai_research.models import AIAnalystResult, CatalystReport, EarningsEvent, SourceEvidence
from ai_research.news_watcher import NewsWatcher
from ai_research.source_policy import (
    OfficialSourceVerifier,
    PolicyDecision,
    actionable_sources_present,
    evaluate_policy,
    evidence_from_headline,
)

if TYPE_CHECKING:
    from config import Settings

logger = structlog.get_logger(__name__)


class CatalystEngine:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._earnings = EarningsWatcher(settings)
        self._news = NewsWatcher(settings)
        self._market_context = MarketContextWatcher(settings)
        self._fundamentals = FundamentalsWatcher(settings)
        self._analyst = AIAnalyst(settings)
        self._source_verifier = OfficialSourceVerifier(settings)

    async def scan_today(self, *, reference_date: date | None = None) -> tuple[CatalystReport, ...]:
        buckets = await self._earnings.buckets(reference_date=reference_date)
        return await self._reports_from_events(buckets.today)

    async def scan_week(self, *, reference_date: date | None = None) -> tuple[CatalystReport, ...]:
        buckets = await self._earnings.buckets(reference_date=reference_date)
        return await self._reports_from_events(buckets.week)

    async def scan_symbol(self, symbol: str) -> CatalystReport:
        events = await self._earnings.scan_window(
            start_date=date.today(),
            end_date=date.today() + timedelta(days=7),
            symbol=symbol.upper(),
        )
        earnings_event = next((event for event in events if event.symbol == symbol.upper()), None)
        return await self._build_report(symbol.upper(), earnings_event=earnings_event)

    async def earnings_buckets(self, *, reference_date: date | None = None) -> EarningsBuckets:
        return await self._earnings.buckets(reference_date=reference_date)

    async def _reports_from_events(self, events: tuple[EarningsEvent, ...]) -> tuple[CatalystReport, ...]:
        unique_symbols = sorted({event.symbol for event in events})
        reports = await asyncio.gather(
            *(self._build_report(symbol, earnings_event=_find_event(events, symbol)) for symbol in unique_symbols)
        )
        ordered = [report for report in reports if report is not None]
        ordered.sort(
            key=lambda report: (
                report.analysis.catalyst_score,
                report.analysis.confidence,
                report.symbol,
            ),
            reverse=True,
        )
        return tuple(ordered)

    async def _build_report(
        self,
        symbol: str,
        *,
        earnings_event: EarningsEvent | None,
    ) -> CatalystReport:
        news_task = self._news.headlines_for_symbol(symbol)
        market_task = self._market_context.snapshot_for_symbol(symbol)
        fundamentals_task = self._fundamentals.snapshot_for_symbol(
            symbol,
            earnings_event=earnings_event,
        )
        results = await asyncio.gather(
            news_task,
            market_task,
            fundamentals_task,
            return_exceptions=True,
        )
        news = results[0] if not isinstance(results[0], BaseException) else ()
        market_context = results[1] if not isinstance(results[1], BaseException) else None
        fundamentals = results[2] if not isinstance(results[2], BaseException) else None
        for i, label in enumerate(("news", "market_context", "fundamentals")):
            if isinstance(results[i], BaseException):
                logger.warning("catalyst.component_failed", symbol=symbol, component=label, error=str(results[i]))
        sources = _collect_sources(
            earnings_event=earnings_event,
            news=news,
            market_context=market_context,
            fundamentals=fundamentals,
        )
        verified_secondary, official_match = await self._source_verifier.verify_secondary_claim(
            symbol=symbol,
            headlines=news,
        )
        if official_match is not None:
            sources = (*sources, official_match)
        policy = evaluate_policy(
            headlines=news,
            sources=sources,
            verified_secondary=verified_secondary,
            official_match=official_match,
        )
        context = {
            "symbol": symbol,
            "policy": {
                "verified": policy.verified,
                "actionable_allowed": policy.actionable_allowed,
                "reason": policy.reason or "unknown",
                "official_source": None if policy.official_source is None else policy.official_source.as_dict(),
            },
            "earnings": None if earnings_event is None else {
                "report_date": earnings_event.report_date.isoformat(),
                "when": earnings_event.when,
                "eps_estimate": (
                    str(earnings_event.eps_estimate) if earnings_event.eps_estimate is not None else None
                ),
                "eps_actual": (
                    str(earnings_event.eps_actual) if earnings_event.eps_actual is not None else None
                ),
                "revenue_estimate": (
                    str(earnings_event.revenue_estimate)
                    if earnings_event.revenue_estimate is not None
                    else None
                ),
                "revenue_actual": (
                    str(earnings_event.revenue_actual)
                    if earnings_event.revenue_actual is not None
                    else None
                ),
            },
            "news": [item.as_dict() for item in news[:10]],
            "market_context": market_context.as_dict() if market_context is not None else None,
            "fundamentals": None if fundamentals is None else fundamentals.as_dict(),
            "sources": [item.as_dict() for item in sources],
            "execution_policy": {
                "analysis_only": True,
                "never_execute_orders": True,
                "final_decision_layers": ["risk_engine", "execution_engine"],
            },
        }
        analysis = await self._analysis_from_policy(
            symbol=symbol,
            context=context,
            policy=policy,
            sources=sources,
        )
        if (
            analysis.catalyst_score >= self._settings.ai_research.min_catalyst_score
            and analysis.confidence >= float(self._settings.ai_research.min_confidence)
        ):
            logger.info(
                "ai.catalyst.high_score",
                symbol=symbol,
                catalyst_score=analysis.catalyst_score,
                confidence=analysis.confidence,
                suggested_action=analysis.suggested_action,
            )
        return CatalystReport(
            symbol=symbol,
            generated_at=datetime.now(UTC),
            earnings=earnings_event,
            news=news,
            market_context=market_context,
            fundamentals=fundamentals,
            analysis=analysis,
            sources=sources,
        )

    async def _analysis_from_policy(
        self,
        *,
        symbol: str,
        context: dict[str, object],
        policy: PolicyDecision,
        sources: tuple[SourceEvidence, ...],
    ) -> AIAnalystResult:
        if not policy.actionable_allowed:
            return AIAnalystResult(
                symbol=symbol,
                catalyst_score=0,
                bias="neutral",
                confidence=0.0,
                expected_volatility="unknown",
                key_reasons=("Context rejected by source policy.",),
                risk_flags=(policy.reason or "unknown",),
                suggested_action="no_trade",
                reason=policy.reason or "unknown",
            )
        if not actionable_sources_present(sources):
            return AIAnalystResult(
                symbol=symbol,
                catalyst_score=0,
                bias="neutral",
                confidence=0.0,
                expected_volatility="unknown",
                key_reasons=("No trusted official or market data source available.",),
                risk_flags=("no_actionable_source",),
                suggested_action="no_trade",
                reason="no_actionable_source",
            )
        try:
            return await self._analyst.analyze(symbol=symbol, context=context)
        except RuntimeError as exc:
            if "OPENAI_API_KEY missing" in str(exc):
                logger.info("catalyst.fmp_fallback", symbol=symbol)
                return self._fmp_rule_based_analysis(symbol=symbol, context=context)
            raise

    def _fmp_rule_based_analysis(
        self,
        *,
        symbol: str,
        context: dict[str, object],
    ) -> AIAnalystResult:
        """Score a symbol using FMP data only (no OpenAI).

        Derived from: price momentum, premarket gap, sector momentum,
        earnings surprise, and news volume. Capped at [0, 100].
        """
        from decimal import Decimal, InvalidOperation

        score = 50
        reasons: list[str] = []
        flags: list[str] = []

        mc = context.get("market_context") or {}
        if isinstance(mc, dict):
            change_pct = _to_decimal(mc.get("change_pct"))
            if change_pct is not None:
                if change_pct >= Decimal("2"):
                    score += 15
                    reasons.append(f"price up {change_pct:.2f}% today")
                elif change_pct <= Decimal("-2"):
                    score -= 15
                    reasons.append(f"price down {change_pct:.2f}% today")
                elif change_pct > Decimal("0"):
                    score += 5
                else:
                    score -= 5

            gap = _to_decimal(mc.get("premarket_gap_pct"))
            if gap is not None:
                if gap >= Decimal("1"):
                    score += 10
                    reasons.append(f"premarket gap +{gap:.2f}%")
                elif gap <= Decimal("-1"):
                    score -= 10
                    reasons.append(f"premarket gap {gap:.2f}%")

            sector_mom = str(mc.get("sector_momentum") or "unknown")
            if sector_mom == "bullish":
                score += 10
                reasons.append(f"sector {mc.get('sector_reference_symbol', '')} bullish")
            elif sector_mom == "bearish":
                score -= 10
                flags.append(f"sector {mc.get('sector_reference_symbol', '')} bearish")

        fundamentals = context.get("fundamentals") or {}
        if isinstance(fundamentals, dict):
            surprise = _to_decimal(fundamentals.get("earnings_surprise"))
            if surprise is not None:
                if surprise > Decimal("0"):
                    score += 20
                    reasons.append(f"positive earnings surprise {surprise:.4f}")
                elif surprise < Decimal("0"):
                    score -= 20
                    flags.append(f"negative earnings surprise {surprise:.4f}")

        news_count = len(context.get("news") or [])
        if news_count >= 5:
            score += 5
            reasons.append(f"{news_count} recent news items")

        score = max(0, min(100, score))

        if score >= 60:
            bias = "bullish"
        elif score <= 40:
            bias = "bearish"
        else:
            bias = "neutral"

        if not reasons:
            reasons.append("no strong catalyst signals from FMP data")

        min_score = self._settings.ai_research.min_catalyst_score
        min_conf = float(self._settings.ai_research.min_confidence)
        confidence = 0.45
        suggested = "watch" if score >= min_score and confidence >= min_conf else "no_trade"

        return AIAnalystResult(
            symbol=symbol,
            catalyst_score=score,
            bias=bias,
            confidence=confidence,
            expected_volatility="medium",
            key_reasons=tuple(reasons),
            risk_flags=tuple(flags) if flags else ("fmp_only_no_openai",),
            suggested_action=suggested,
            reason="rule-based scoring from FMP data (no OpenAI key configured)",
        )


def _to_decimal(value: object):
    from decimal import Decimal, InvalidOperation
    if value is None or value == "" or value == "unknown":
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _find_event(events: tuple[EarningsEvent, ...], symbol: str) -> EarningsEvent | None:
    return next((event for event in events if event.symbol == symbol.upper()), None)


def _collect_sources(
    *,
    earnings_event: EarningsEvent | None,
    news: tuple,
    market_context,
    fundamentals,
) -> tuple[SourceEvidence, ...]:
    items: list[SourceEvidence] = []
    if earnings_event is not None:
        items.extend(earnings_event.evidences)
    items.extend(evidence_from_headline(item) for item in news)
    if market_context is not None:
        items.extend(market_context.evidences)
    if fundamentals is not None:
        items.extend(fundamentals.evidences)
    return tuple(items)
