"""Claude Haiku signal confirmation filter.

Called once per ENTER signal (never for exits). Asks Claude to approve or deny
the entry based on technical context and any available catalyst data.

Design principles:
- Fail-open: any API failure → approve so trading continues uninterrupted.
- Cache per (symbol, action_type, date): one call per direction per day.
  A mean-reversion ENTER_LONG for SPY on Monday costs one call; subsequent
  bars that also trigger do not pay again.
- Exits bypass the filter completely — we never block a closing trade.
- Haiku is used (not Sonnet) to keep cost ~$0.001 per confirmation.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Callable

import httpx
import structlog

if TYPE_CHECKING:
    from models import Signal

logger = structlog.get_logger(__name__)

_ENTER_ACTIONS = {"ENTER_LONG", "ENTER_SHORT"}

_PROMPT_TEMPLATE = """\
You are a trade entry filter for an algorithmic trading system.
Evaluate this entry signal and respond with JSON only — no prose.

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
  Score (0-100):    {catalyst_score}  (>=75 → trade-worthy)
  Bias:             {bias}
  Suggested action: {suggested_action}

Market time: {market_time} ET

Respond ONLY with this JSON:
{{"approve": true, "reason": "one brief sentence"}}
or
{{"approve": false, "reason": "one brief sentence"}}

Approve if: indicators align with the action, no obvious adverse context.
Deny if: conflicting signals, earnings imminent on wrong side, or catalyst score is 0 with neutral/bearish bias."""


@dataclass(frozen=True)
class FilterDecision:
    approved: bool
    reason: str
    cached: bool = False
    latency_ms: float = 0.0


@dataclass
class SignalFilter:
    """Claude Haiku-based entry confirmation filter.

    Parameters
    ----------
    api_key:
        Anthropic API key. Empty string disables the filter (fail-open).
    model:
        Claude model ID. Defaults to Haiku for cost efficiency.
    timeout_seconds:
        HTTP timeout for each API call. Fail-open on timeout.
    get_catalyst_context:
        Optional callable taking a symbol string and returning a dict with
        keys ``catalyst_score``, ``bias``, ``suggested_action``. Used to
        enrich the prompt with fundamental context.
    """

    api_key: str
    model: str = "claude-haiku-4-5-20251001"
    timeout_seconds: float = 10.0
    get_catalyst_context: Callable[[str], dict[str, Any] | None] | None = None

    _cache: dict[str, FilterDecision] = field(default_factory=dict, init=False, repr=False)
    _http: httpx.AsyncClient | None = field(default=None, init=False, repr=False)

    @property
    def enabled(self) -> bool:
        return bool(self.api_key)

    def _client(self) -> httpx.AsyncClient:
        if self._http is None or self._http.is_closed:
            self._http = httpx.AsyncClient(
                base_url="https://api.anthropic.com",
                headers={
                    "x-api-key": self.api_key,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                timeout=self.timeout_seconds,
            )
        return self._http

    async def should_enter(
        self,
        signal: Signal,
        reference_price: Decimal,
    ) -> FilterDecision:
        """Return a FilterDecision for this ENTER signal.

        Always returns approved=True for EXIT signals.
        Fails open on any error.
        """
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
            return FilterDecision(
                approved=cached.approved,
                reason=cached.reason,
                cached=True,
            )

        try:
            decision = await self._call_claude(signal, reference_price)
        except Exception as exc:
            logger.warning(
                "signal_filter.api_failed",
                symbol=signal.symbol,
                error=str(exc),
            )
            return FilterDecision(approved=True, reason="filter_unavailable")

        self._cache[cache_key] = decision
        return decision

    async def _call_claude(
        self,
        signal: Signal,
        reference_price: Decimal,
    ) -> FilterDecision:
        features = signal.features or {}
        catalyst = (
            self.get_catalyst_context(signal.symbol)
            if self.get_catalyst_context
            else None
        ) or {}

        close = features.get("close", float(reference_price))
        bb_upper = features.get("bollinger_upper")
        bb_lower = features.get("bollinger_lower")
        bb_pct = "N/A"
        if bb_upper and bb_lower and bb_upper != bb_lower:
            bb_pct = f"{(close - bb_lower) / (bb_upper - bb_lower):.2f}"

        now_et = datetime.now(timezone.utc).strftime("%H:%M")

        prompt = _PROMPT_TEMPLATE.format(
            symbol=signal.symbol,
            action=signal.action.value,
            price=f"{float(reference_price):.2f}",
            rsi=f"{features.get('rsi', 'N/A'):.1f}" if isinstance(features.get("rsi"), float) else "N/A",
            bb_pct=bb_pct,
            adx=f"{features.get('adx', 'N/A'):.1f}" if isinstance(features.get("adx"), float) else "N/A",
            atr=f"{features.get('atr', 'N/A'):.4f}" if isinstance(features.get("atr"), float) else "N/A",
            ema_fast=f"{features.get('ema_fast', 'N/A'):.2f}" if isinstance(features.get("ema_fast"), float) else "N/A",
            ema_slow=f"{features.get('ema_slow', 'N/A'):.2f}" if isinstance(features.get("ema_slow"), float) else "N/A",
            volatility=f"{features.get('volatility', 'N/A'):.4f}" if isinstance(features.get("volatility"), float) else "N/A",
            catalyst_score=catalyst.get("catalyst_score", "N/A"),
            bias=catalyst.get("bias", "unknown"),
            suggested_action=catalyst.get("suggested_action", "unknown"),
            market_time=now_et,
        )

        body = {
            "model": self.model,
            "max_tokens": 64,
            "messages": [{"role": "user", "content": prompt}],
        }

        t0 = time.monotonic()
        resp = await self._client().post("/v1/messages", json=body)
        latency_ms = (time.monotonic() - t0) * 1000

        resp.raise_for_status()
        data = resp.json()
        text = data["content"][0]["text"].strip()

        parsed = json.loads(text)
        approved = bool(parsed.get("approve", True))
        reason = str(parsed.get("reason", ""))[:200]

        logger.info(
            "signal_filter.decision",
            symbol=signal.symbol,
            action=signal.action.value,
            approved=approved,
            reason=reason,
            latency_ms=round(latency_ms),
        )

        return FilterDecision(approved=approved, reason=reason, latency_ms=latency_ms)

    async def aclose(self) -> None:
        if self._http and not self._http.is_closed:
            await self._http.aclose()
