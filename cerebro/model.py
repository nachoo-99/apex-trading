"""How ``cerebro/`` asks Claude for something: the key, the call and what it cost."""

from __future__ import annotations

import json
import re
import sys
from typing import Any

# Not ANTHROPIC_API_KEY: the bot reads that one from the same .env and would
# start asking a model about every entry (ai_research/signal_filter.py).
KEY_NAME = "CEREBRO_ANTHROPIC_API_KEY"
MODEL = "claude-opus-5-6"
PRICE_IN, PRICE_OUT = 4e-6, 20e-6  # dollars per token


class PlanError(Exception):
    """The model gave nothing usable today."""


def connect(env: dict[str, str], *, check: bool = False) -> Any:
    """A client with the key of ``env``. ``check`` tries the key, which is free."""
    import anthropic  # noqa: PLC0415  # only installed for the commands that ask

    if not env.get(KEY_NAME):
        sys.exit(f"Falta {KEY_NAME} en .env")
    client = anthropic.Anthropic(api_key=env[KEY_NAME])
    if check:
        try:
            client.models.retrieve(MODEL)
        except anthropic.APIError as exc:
            sys.exit(f"Anthropic no aceptó la clave: {type(exc).__name__}")
        print("Anthropic aceptó la clave.")
    return client


def closed(properties: dict[str, Any]) -> dict[str, Any]:
    """Schema of an object with exactly these properties."""
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def ask(client: Any, system: str, schema: dict[str, Any], prompt: str, effort: str) -> Any:
    return client.beta.messages.create(
        model=MODEL,
        max_tokens=16000,
        system=system,
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
        # If a safety filter declines by mistake, another model answers.
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        messages=[{"role": "user", "content": prompt}],
    )


def cost(response: Any) -> float:
    usage = response.usage
    return float(usage.input_tokens * PRICE_IN + usage.output_tokens * PRICE_OUT)


def read_answer(response: Any) -> dict[str, Any]:
    texts = [block.text for block in response.content if block.type == "text"]
    if response.stop_reason != "end_turn" or not texts:
        raise PlanError(f"el modelo no dio una respuesta ({response.stop_reason})")
    return dict(json.loads(texts[-1]))


def clean(text: Any, limit: int) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", str(text or "")).split())[:limit]


def safe(text: str) -> str:
    """Model text reaches Telegram: no links that somebody else could have planted."""
    return re.sub(r"(https?://|www\.)\S+", "[enlace]", clean(text, 400))
