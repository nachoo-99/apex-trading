"""LLM-based signal confirmation filter.

Called once per ENTER signal (never for exits). Asks an LLM to approve or deny
the entry based on technical context and catalyst data.

Supported providers
-------------------
* ``"anthropic"``  — Claude models via api.anthropic.com
* ``"openai"``     — Any OpenAI-compatible endpoint (Groq, Together, OpenRouter…)

Groq free tier (recommended when Anthropic credits unavailable)
  - Free account at console.groq.com, no credit card required.
  - ``llama-3.3-70b-versatile``: 1 000 req/day free (≫ our ~12/day).
  - Set GROQ_API_KEY + SIGNAL_FILTER_PROVIDER=openai +
    SIGNAL_FILTER_BASE_URL=https://api.groq.com/openai/v1 +
    SIGNAL_FILTER_MODEL=llama-3.3-70b-versatile

Design
------
- Fail-open: any API failure → approve so trading continues.
- Cache per (symbol, action_type, date): one call per direction per day.
- Exits bypass the filter — we never block a closing trade.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Callable, Literal

import httpx
import structlog

if TYPE_CHECKING:
    from models import Signal

logger = structlog.get_logger(__name__)

_ENTER_ACTIONS = {"ENTER_LONG", "ENTER_SHORT"}

_PROMPT_TEMPLATE = """\
You are a trade entry filter for an algorithmic trading system.
Evaluate this entry signal and respond with JSON only — no prose, no markdown.

Symbol: {symbol}
Action: {action}
Reference price: {price}

Technical indicators:
  RSI:              {rsi}
  Bollinger %B:     {bb_pct}  (0=lower band, 1=upper band)
  ADX:              {adx}
  ATR:              {atr}
  EMA fast:         {ema_fast}
  EMA slow:         {ema_slow}
  Volatility (std): {volatility}

Catalyst context:
  Score (0-100):    {catalyst_score}  (>=75 trade-worthy, 0=no data)
  Bias:             {bias}
  Suggested action: {suggested_action}

Market time: {market_time} ET

Respond ONLY with this exact JSON (no other text):
{{"approve": true, "reason": "one brief sentence"}}
or
{{"approve": false, "reason": "one brief sentence"}}

Approve if: indicators align with the stated action, no obvious adverse context.
Deny if: conflicting signals, earnings imminent on wrong side, or catalyst_score=0 with bearish bias."""

Provider = Literal["anthropic", "openai"]


@dataclass(frozen=True)
class FilterDecision:
    approved: bool
    reason: str
    cached: bool = False
    latency_ms: float = 0.0


@dataclass
class SignalFilter:
    """LLM-based entry confirmation filter supporting Anthropic and Groq/OpenAI.

    Parameters
    ----------
    api_key:
        API key for the chosen provider. Empty string disables the filter.
    provider:
        ``"anthropic"`` or ``"openai"`` (OpenAI-compatible, e.g. Groq).
    model:
        Model ID to use.
    base_url:
        API base URL. Defaults per provider; override for Groq/custom endpoints.
    timeout_seconds:
        HTTP timeout. Fail-open on timeout.
    get_catalyst_context:
        Optional callable taking a symbol and returning a dict with
        ``catalyst_score``, ``bias``, ``suggested_action``.
    """

    api_key: str
    provider: Provider = "anthropic"
    model: str = "claude-haiku-4-5-20251001"
    base_url: str = ""
    timeout_seconds: float = 10.0
    get_catalyst_context: Callable[[str], dict[str, Any] | None] | None = None

    _cache: dict[str, FilterDecision] = field(default_factory=dict, init=False, repr=False)
    _http: httpx.AsyncClient | None = field(default=None, init=False, repr=False)

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def _effective_base_url(self) -> str:
        if self.base_url:
            return self.base_url
        if self.provider == "anthropic":
            return "https://api.anthropic.com"
        return "https://api.openai.com"

    def _client(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            if self.provider == "anthropic":
                headers = {
                    "x-api-key": self.api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                }
            else:
                headers = {
                    "Authorization": f"Bearer {self.api_key}",
                    "content-type": "application/json",
                }
            self._http = httpx.AsyncClient(
                base_url=self._effective_base_url(),
                headers=headers,
                timeout=self.timeout_seconds,
            )
        return self._http

    # ------------------------------------------------------------------

    async def should_enter(
        self,
        signal: Signal,
        reference_price: Decimal,
    ) -> FilterDecision:
        """Return a FilterDecision for this signal. Fails open on any error."""
        if signal.action.value not in _ENTER_ACTIONS:
            return FilterDecision(approved=True, reason="exit_bypass")

        if not self.enabled:
            return FilterDecision(approved=True, reason="filter_disabled")

        cache_key = f"{signal.symbol}:{signal.action.value}:{date.today().isoformat()}"
        if cache_key in self._cache:
            cached = self._cache[cache_key]
            logger.debug(
                "signal_filter.cache_hit",
                symbol=signal.symbol,
                action=signal.action.value,
                approved=cached.approved,
            )
            return FilterDecision(approved=cached.approved, reason=cached.reason, cached=True)

        try:
            decision = await self._call_llm(signal, reference_price)
        except Exception as exc:
            logger.warning("signal_filter.api_failed", symbol=signal.symbol, error=str(exc))
            return FilterDecision(approved=True, reason="filter_unavailable")

        self._cache[cache_key] = decision
        return decision

    # ------------------------------------------------------------------

    async def _call_llm(self, signal: Signal, reference_price: Decimal) -> FilterDecision:
        prompt = self._build_prompt(signal, reference_price)
        t0 = time.monotonic()

        if self.provider == "anthropic":
            text = await self._call_anthropic(prompt)
        else:
            text = await self._call_openai_compatible(prompt)

        latency_ms = (time.monotonic() - t0) * 1000

        # Extract JSON — handle models that wrap it in ```json``` fences
        text = text.strip()
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
            text = text.strip()

        parsed = json.loads(text)
        approved = bool(parsed.get("approve", True))
        reason = str(parsed.get("reason", ""))[:200]

        logger.info(
            "signal_filter.decision",
            symbol=signal.symbol,
            action=signal.action.value,
            approved=approved,
            reason=reason,
            provider=self.provider,
            model=self.model,
            latency_ms=round(latency_ms),
        )
        return FilterDecision(approved=approved, reason=reason, latency_ms=latency_ms)

    async def _call_anthropic(self, prompt: str) -> str:
        body = {
            "model": self.model,
            "max_tokens": 80,
            "messages": [{"role": "user", "content": prompt}],
        }
        resp = await self._client().post("/v1/messages", json=body)
        resp.raise_for_status()
        return resp.json()["content"][0]["text"]

    async def _call_openai_compatible(self, prompt: str) -> str:
        body = {
            "model": self.model,
            "max_tokens": 80,
            "temperature": 0.0,
            "messages": [{"role": "user", "content": prompt}],
        }
        resp = await self._client().post("/v1/chat/completions", json=body)
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]

    # ------------------------------------------------------------------

    def _build_prompt(self, signal: Signal, reference_price: Decimal) -> str:
        features = signal.features or {}
        catalyst = (
            self.get_catalyst_context(signal.symbol) if self.get_catalyst_context else None
        ) or {}

        close = features.get("close", float(reference_price))
        bb_upper = features.get("bollinger_upper")
        bb_lower = features.get("bollinger_lower")
        bb_pct = "N/A"
        if bb_upper and bb_lower and bb_upper != bb_lower:
            bb_pct = f"{(close - bb_lower) / (bb_upper - bb_lower):.2f}"

        def _fmt(key: str) -> str:
            v = features.get(key)
            return f"{v:.4f}" if isinstance(v, float) else "N/A"

        def _fmt2(key: str) -> str:
            v = features.get(key)
            return f"{v:.1f}" if isinstance(v, float) else "N/A"

        return _PROMPT_TEMPLATE.format(
            symbol=signal.symbol,
            action=signal.action.value,
            price=f"{float(reference_price):.2f}",
            rsi=_fmt2("rsi"),
            bb_pct=bb_pct,
            adx=_fmt2("adx"),
            atr=_fmt("atr"),
            ema_fast=f"{features['ema_fast']:.2f}" if isinstance(features.get("ema_fast"), float) else "N/A",
            ema_slow=f"{features['ema_slow']:.2f}" if isinstance(features.get("ema_slow"), float) else "N/A",
            volatility=_fmt("volatility"),
            catalyst_score=catalyst.get("catalyst_score", "N/A"),
            bias=catalyst.get("bias", "unknown"),
            suggested_action=catalyst.get("suggested_action", "unknown"),
            market_time=datetime.now(timezone.utc).strftime("%H:%M"),
        )

    async def aclose(self) -> None:
        if self._http and not self._http.is_closed:
            await self._http.aclose()
