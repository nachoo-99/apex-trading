"""Stream envelope codec.

Every message on a Redis stream is wrapped in a tiny envelope:

```
{
    "v":   "1",                  # schema version
    "kind": "signal"|"order"|…,   # payload type
    "ts":  "2026-04-22T…Z",       # produced_at (iso)
    "id":  "<uuid>",              # message uuid (dedup / tracing)
    "payload": "<json>"           # JSON-encoded pydantic model
}
```

We keep the envelope as string-valued fields because Redis Streams field
values are byte strings — avoiding binary payloads makes ``redis-cli
XRANGE`` debugging trivial.

Pydantic models (:class:`Signal`, :class:`Order`, :class:`Fill`,
:class:`Quote`) register their JSON (de)serialisers on import. Using
:func:`model_dump_json` / :func:`model_validate_json` preserves Decimals
via pydantic's own string round-trip.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from models import Fill, Order, Quote, Signal

SCHEMA_VERSION = "1"

# ---------------------------------------------------------------------------
# Codec registry
# ---------------------------------------------------------------------------

Encoder = Callable[[Any], str]
Decoder = Callable[[str], Any]


@dataclass(slots=True)
class _Codec:
    encode: Encoder
    decode: Decoder


_REGISTRY: dict[str, _Codec] = {}


def register_codec(kind: str, *, encode: Encoder, decode: Decoder) -> None:
    _REGISTRY[kind] = _Codec(encode=encode, decode=decode)


# Built-ins — every model with a JSON round-trip.
for _kind, _model in (
    ("signal", Signal),
    ("order", Order),
    ("fill", Fill),
    ("quote", Quote),
):
    register_codec(
        _kind,
        encode=lambda m, _k=_kind: m.model_dump_json(),
        decode=lambda s, _m=_model: _m.model_validate_json(s),
    )


# Plain JSON payloads (e.g., heartbeats).
register_codec("raw", encode=json.dumps, decode=json.loads)

# News events — dict payload, plain JSON round-trip.
register_codec("news", encode=json.dumps, decode=json.loads)


# ---------------------------------------------------------------------------
# Envelope
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Envelope:
    kind: str
    payload: Any
    id: UUID = field(default_factory=uuid4)
    produced_at: datetime = field(default_factory=lambda: datetime.now(tz=UTC))

    def to_fields(self) -> dict[str, str]:
        codec = _REGISTRY.get(self.kind)
        if codec is None:
            raise ValueError(f"no codec for kind={self.kind!r}")
        return {
            "v": SCHEMA_VERSION,
            "kind": self.kind,
            "ts": self.produced_at.isoformat(),
            "id": str(self.id),
            "payload": codec.encode(self.payload),
        }


def encode_envelope(kind: str, payload: Any) -> dict[str, str]:
    return Envelope(kind=kind, payload=payload).to_fields()


def decode_envelope(fields: dict[str, str]) -> Envelope:
    kind = fields.get("kind", "raw")
    codec = _REGISTRY.get(kind)
    if codec is None:
        raise ValueError(f"unknown kind={kind!r} in envelope")
    raw = fields.get("payload", "")
    payload = codec.decode(raw)
    return Envelope(
        kind=kind,
        payload=payload,
        id=UUID(fields["id"]) if "id" in fields else uuid4(),
        produced_at=(
            datetime.fromisoformat(fields["ts"])
            if "ts" in fields
            else datetime.now(tz=UTC)
        ),
    )
