from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from ai_research._http import JSONHTTPClient
from ai_research.models import NewsHeadline, SourceEvidence, SourceType

if TYPE_CHECKING:
    from collections.abc import Iterable

    from config import Settings

_FORBIDDEN_HINTS = ("twitter.com", "x.com", "reddit.com", "discord", "telegram", "blog", "substack")
_OFFICIAL_HINTS = ("sec.gov", "investor", "investors", "ir.")
_SECONDARY_HINTS = ("benzinga", "reuters", "bloomberg", "marketwatch", "finance.yahoo")
_CATALYST_KEYWORDS = (
    "earnings",
    "guidance",
    "buyback",
    "merger",
    "lawsuit",
    "regulatory action",
)


def classify_source(*, source: str, url: str | None) -> SourceType:
    host = _host(url)
    haystack = f"{source} {host}".lower().strip()
    if not url:
        return SourceType.FORBIDDEN
    if any(token in haystack for token in _FORBIDDEN_HINTS):
        return SourceType.FORBIDDEN
    if any(token in host for token in _OFFICIAL_HINTS) or host.endswith("sec.gov"):
        return SourceType.OFFICIAL
    if any(token in haystack for token in _SECONDARY_HINTS):
        return SourceType.SECONDARY
    return SourceType.SECONDARY


def headline_requires_official_confirmation(headline: NewsHeadline) -> bool:
    text = headline.headline.lower()
    return any(term in text for term in _CATALYST_KEYWORDS)


def actionable_sources_present(sources: Iterable[SourceEvidence]) -> bool:
    return any(
        source.verified and source.source_type in {SourceType.OFFICIAL, SourceType.MARKET_DATA}
        for source in sources
    )


def official_sources(sources: Iterable[SourceEvidence]) -> tuple[SourceEvidence, ...]:
    return tuple(
        source
        for source in sources
        if source.verified and source.source_type == SourceType.OFFICIAL
    )


def discard_forbidden_headlines(headlines: Iterable[NewsHeadline]) -> tuple[NewsHeadline, ...]:
    return tuple(item for item in headlines if item.source_type != SourceType.FORBIDDEN)


@dataclass(slots=True, frozen=True)
class PolicyDecision:
    actionable_allowed: bool
    verified: bool
    reason: str | None
    official_source: SourceEvidence | None


class OfficialSourceVerifier:
    def __init__(self, settings: Settings) -> None:
        self._http = JSONHTTPClient(timeout_seconds=settings.ai_research.request_timeout_seconds)
        self._headers = {
            "User-Agent": "APEX Trading Research contact=ops@example.com",
            "Accept": "application/json",
        }
        self._ticker_map_url = "https://www.sec.gov/files/company_tickers.json"

    async def verify_secondary_claim(
        self,
        *,
        symbol: str,
        headlines: Iterable[NewsHeadline],
    ) -> tuple[bool, SourceEvidence | None]:
        if not any(headline_requires_official_confirmation(item) for item in headlines):
            return False, None
        sec_source = await self._latest_relevant_sec_source(symbol)
        if sec_source is not None:
            return True, sec_source
        ir_source = _latest_investor_relations_source(headlines)
        if ir_source is not None:
            return True, ir_source
        return False, None

    async def _latest_relevant_sec_source(self, symbol: str) -> SourceEvidence | None:
        cik = await self._cik_for_symbol(symbol)
        if cik is None:
            return None
        submissions = await self._http.get_json(
            f"https://data.sec.gov/submissions/CIK{cik}.json",
            headers=self._headers,
        )
        recent = submissions.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        filing_dates = recent.get("filingDate", [])
        accession_numbers = recent.get("accessionNumber", [])
        primary_docs = recent.get("primaryDocument", [])
        cutoff = datetime.now(UTC) - timedelta(days=14)
        for form, filing_date, accession, doc in zip(forms, filing_dates, accession_numbers, primary_docs, strict=False):
            if str(form) not in {"8-K", "10-Q", "10-K", "6-K", "20-F"}:
                continue
            try:
                filed_at = datetime.fromisoformat(f"{filing_date}T00:00:00+00:00")
            except ValueError:
                continue
            if filed_at < cutoff:
                continue
            accession_clean = str(accession).replace("-", "")
            url = (
                f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
                f"{accession_clean}/{doc}"
            )
            return SourceEvidence(
                label=f"SEC {form}",
                source_type=SourceType.OFFICIAL,
                source_url=url,
                verified=True,
                verification_method="sec_edgar_recent_filing",
                timestamp=filed_at,
            )
        return None

    async def _cik_for_symbol(self, symbol: str) -> str | None:
        payload = await self._http.get_json(self._ticker_map_url, headers=self._headers)
        if not isinstance(payload, dict):
            return None
        for item in payload.values():
            if str(item.get("ticker", "")).upper() == symbol.upper():
                return str(item.get("cik_str", "")).zfill(10)
        return None


def evaluate_policy(
    *,
    headlines: Iterable[NewsHeadline],
    sources: Iterable[SourceEvidence],
    verified_secondary: bool,
    official_match: SourceEvidence | None,
) -> PolicyDecision:
    original = tuple(headlines)
    filtered = discard_forbidden_headlines(original)
    if not filtered and original:
        return PolicyDecision(
            actionable_allowed=False,
            verified=False,
            reason="forbidden_source",
            official_source=None,
        )
    if any(headline_requires_official_confirmation(item) for item in filtered) and not verified_secondary:
        return PolicyDecision(
            actionable_allowed=False,
            verified=False,
            reason="unverified_secondary_source",
            official_source=None,
        )
    if actionable_sources_present(sources):
        return PolicyDecision(
            actionable_allowed=True,
            verified=True,
            reason=None,
            official_source=official_match or next(iter(official_sources(sources)), None),
        )
    return PolicyDecision(
        actionable_allowed=False,
        verified=False,
        reason="no_actionable_source",
        official_source=None,
    )


def evidence_from_headline(headline: NewsHeadline) -> SourceEvidence:
    return SourceEvidence(
        label=headline.source,
        source_type=headline.source_type,
        source_url=headline.url,
        verified=headline.verified,
        verification_method=headline.verification_method,
        timestamp=headline.timestamp,
    )


def _latest_investor_relations_source(headlines: Iterable[NewsHeadline]) -> SourceEvidence | None:
    official = [
        evidence_from_headline(item)
        for item in headlines
        if item.source_type == SourceType.OFFICIAL and item.verified
    ]
    if not official:
        return None
    official.sort(key=lambda item: item.timestamp, reverse=True)
    return official[0]


def _host(url: str | None) -> str:
    if not url:
        return ""
    return urlparse(url).netloc.lower()
