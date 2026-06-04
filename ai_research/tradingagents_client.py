"""TradingAgents multi-agent client — passive observability layer.

Wraps TradingAgentsGraph.propagate() to run pre-market once per day.
Results are logged and published to Prometheus but do NOT filter any trades
until week 4 (semana 4, 22-26 junio), when the conviction score will be
validated against the FMP baseline and potentially activated as a hard filter.

Architecture:
  propagate() is a synchronous, blocking call (LangGraph chain + multiple
  LLM calls). We run it in a thread via asyncio.to_thread() to avoid
  blocking the event loop. Each symbol gets its own timeout.

Signal mapping (5-tier → numeric score):
  Buy         → 85  (strong bullish)
  Overweight  → 70  (mild bullish)
  Hold        → 50  (neutral)
  Underweight → 30  (mild bearish)
  Sell        → 15  (strong bearish)
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from datetime import date
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

_SIGNAL_TO_SCORE: dict[str, int] = {
    "Buy": 85,
    "Overweight": 70,
    "Hold": 50,
    "Underweight": 30,
    "Sell": 15,
}

_SIGNAL_TO_BIAS: dict[str, str] = {
    "Buy": "bullish",
    "Overweight": "bullish",
    "Hold": "neutral",
    "Underweight": "bearish",
    "Sell": "bearish",
}

_KNOWN_SIGNALS = ("Buy", "Overweight", "Hold", "Underweight", "Sell")


@dataclass(frozen=True)
class ConvictionResult:
    symbol: str
    signal: str       # Buy | Overweight | Hold | Underweight | Sell
    score: int        # 15 | 30 | 50 | 70 | 85
    bias: str         # bullish | neutral | bearish
    reasoning: str    # first 2000 chars of the full Portfolio Manager decision
    analysis_date: str  # YYYY-MM-DD

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "signal": self.signal,
            "score": self.score,
            "bias": self.bias,
            "reasoning": self.reasoning,
            "analysis_date": self.analysis_date,
        }


class TradingAgentsClient:
    """Async wrapper around TradingAgentsGraph with timeout and graceful degradation."""

    def __init__(
        self,
        *,
        anthropic_api_key: str,
        deep_model: str = "claude-sonnet-4-6",
        quick_model: str = "claude-haiku-4-5-20251001",
        timeout_seconds: int = 150,
    ) -> None:
        self._api_key = anthropic_api_key
        self._deep_model = deep_model
        self._quick_model = quick_model
        self._timeout = timeout_seconds
        self._available = _check_tradingagents_available()
        if self._available:
            logger.info(
                "tradingagents.client.ready",
                deep=deep_model,
                quick=quick_model,
                timeout=timeout_seconds,
            )
        else:
            logger.warning(
                "tradingagents.client.unavailable",
                reason="package not installed — run: pip install 'tradingagents @ git+https://github.com/TauricResearch/TradingAgents.git'",
            )

    @property
    def available(self) -> bool:
        return self._available

    async def analyze(
        self,
        symbol: str,
        analysis_date: date | None = None,
    ) -> ConvictionResult | None:
        """Run the multi-agent analysis for a symbol. Returns None on any failure."""
        if not self._available:
            return None
        d = (analysis_date or date.today()).isoformat()
        logger.info("tradingagents.analyzing", symbol=symbol, date=d)
        try:
            result = await asyncio.wait_for(
                asyncio.to_thread(self._run_sync, symbol, d),
                timeout=self._timeout,
            )
            logger.info(
                "tradingagents.result",
                symbol=symbol,
                signal=result.signal,
                score=result.score,
                bias=result.bias,
            )
            return result
        except TimeoutError:
            logger.warning(
                "tradingagents.timeout",
                symbol=symbol,
                timeout_s=self._timeout,
            )
            return None
        except Exception as exc:
            logger.warning("tradingagents.error", symbol=symbol, error=str(exc))
            return None

    def _run_sync(self, symbol: str, analysis_date: str) -> ConvictionResult:
        """Blocking — must be called inside asyncio.to_thread()."""
        os.environ.setdefault("ANTHROPIC_API_KEY", self._api_key)
        os.environ["ANTHROPIC_API_KEY"] = self._api_key

        from tradingagents.default_config import DEFAULT_CONFIG  # type: ignore[import-not-found]
        from tradingagents.graph.trading_graph import TradingAgentsGraph  # type: ignore[import-not-found]

        config = DEFAULT_CONFIG.copy()
        config["llm_provider"] = "anthropic"
        config["deep_think_llm"] = self._deep_model
        config["quick_think_llm"] = self._quick_model
        config["max_debate_rounds"] = 1
        config["max_risk_discuss_rounds"] = 1

        ta = TradingAgentsGraph(debug=False, config=config)
        final_state, signal = ta.propagate(symbol, analysis_date)

        reasoning = str(final_state.get("final_trade_decision", ""))[:2000]
        signal_str = _normalize_signal(str(signal) if signal else "Hold")

        return ConvictionResult(
            symbol=symbol,
            signal=signal_str,
            score=_SIGNAL_TO_SCORE.get(signal_str, 50),
            bias=_SIGNAL_TO_BIAS.get(signal_str, "neutral"),
            reasoning=reasoning,
            analysis_date=analysis_date,
        )


def _normalize_signal(raw: str) -> str:
    """Map any raw string output to the canonical 5-tier signal."""
    for known in _KNOWN_SIGNALS:
        if known.lower() in raw.lower():
            return known
    return "Hold"


def _check_tradingagents_available() -> bool:
    try:
        import tradingagents.graph.trading_graph  # type: ignore[import-not-found]  # noqa: F401
        return True
    except Exception:
        return False
