"""AI research layer for pre-trade catalyst analysis.

This package never submits orders. It only gathers context and emits
research reports that other layers may consume.
"""

from ai_research.ai_analyst import AIAnalyst
from ai_research.catalyst_engine import CatalystEngine
from ai_research.models import (
    AIAnalystResult,
    CatalystReport,
    EarningsEvent,
    FundamentalSnapshot,
    MarketContextSnapshot,
    NewsHeadline,
    SourceEvidence,
    SourceType,
)
from ai_research.source_policy import OfficialSourceVerifier, PolicyDecision

__all__ = [
    "AIAnalyst",
    "AIAnalystResult",
    "CatalystEngine",
    "CatalystReport",
    "EarningsEvent",
    "FundamentalSnapshot",
    "MarketContextSnapshot",
    "NewsHeadline",
    "OfficialSourceVerifier",
    "PolicyDecision",
    "SourceEvidence",
    "SourceType",
]
