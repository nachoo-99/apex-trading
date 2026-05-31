from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import structlog

from ai_research._http import JSONHTTPClient
from ai_research.models import AIAnalystResult

if TYPE_CHECKING:
    from config import Settings

logger = structlog.get_logger(__name__)


_ANALYST_SCHEMA: dict[str, Any] = {
    "name": "catalyst_report",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "symbol": {"type": "string"},
            "catalyst_score": {"type": "integer", "minimum": 0, "maximum": 100},
            "bias": {"type": "string", "enum": ["bullish", "bearish", "neutral"]},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "expected_volatility": {
                "type": "string",
                "enum": ["low", "medium", "high", "unknown"],
            },
            "key_reasons": {"type": "array", "items": {"type": "string"}},
            "risk_flags": {"type": "array", "items": {"type": "string"}},
            "suggested_action": {
                "type": "string",
                "enum": ["watch", "small_buy", "avoid", "no_trade"],
            },
            "reason": {"type": ["string", "null"]},
        },
        "required": [
            "symbol",
            "catalyst_score",
            "bias",
            "confidence",
            "expected_volatility",
            "key_reasons",
            "risk_flags",
            "suggested_action",
            "reason",
        ],
    },
}


class AIAnalyst:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._http = JSONHTTPClient(
            timeout_seconds=settings.ai_research.request_timeout_seconds
        )

    async def analyze(self, *, symbol: str, context: dict[str, Any]) -> AIAnalystResult:
        api_key = self._settings.ai_research.openai_api_key.get_secret_value()
        if not api_key:
            raise RuntimeError("OPENAI_API_KEY missing")

        payload = {
            "model": self._settings.ai_research.openai_model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are an equity catalyst analyst. "
                        "You may analyze only verified context and trusted market data already supplied. "
                        "Do not use unverified secondary claims as actionable evidence. "
                        "Do not invent missing facts. If data is missing, say unknown. "
                        "Return only the requested JSON schema. "
                        "Never recommend automatic execution. "
                        "Base your answer only on the provided structured context."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(_normalize_unknowns(context), ensure_ascii=False),
                },
            ],
            "response_format": {
                "type": "json_schema",
                "json_schema": _ANALYST_SCHEMA,
            },
        }
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        try:
            response = await self._http.post_json(
                "https://api.openai.com/v1/chat/completions",
                json_body=payload,
                headers=headers,
            )
            content = response["choices"][0]["message"]["content"]
            parsed = json.loads(content)
            result = AIAnalystResult(
                symbol=str(parsed["symbol"]).upper(),
                catalyst_score=int(parsed["catalyst_score"]),
                bias=str(parsed["bias"]),
                confidence=float(parsed["confidence"]),
                expected_volatility=str(parsed["expected_volatility"]),
                key_reasons=tuple(str(item) for item in parsed["key_reasons"]),
                risk_flags=tuple(str(item) for item in parsed["risk_flags"]),
                suggested_action=str(parsed["suggested_action"]),
                reason=None if parsed.get("reason") is None else str(parsed["reason"]),
            )
        except Exception as exc:
            logger.warning("ai.analysis.failed", symbol=symbol.upper(), error=str(exc))
            raise
        logger.info(
            "ai.analysis.completed",
            symbol=result.symbol,
            catalyst_score=result.catalyst_score,
            confidence=result.confidence,
            bias=result.bias,
        )
        return result


def _normalize_unknowns(value: Any) -> Any:
    if value is None:
        return "unknown"
    if isinstance(value, dict):
        return {key: _normalize_unknowns(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize_unknowns(item) for item in value]
    return value
