"""Redis Streams bus — the nervous system of APEX.

Every module talks to every other via streams, never direct calls:

* ``market_data``  — OHLCV bars from the aggregator.
* ``signals``      — strategy output, pre-risk.
* ``orders``       — risk-approved orders submitted to broker.
* ``fills``        — broker confirmations.
* ``news``         — sentiment-scored news events.

Consumer groups give us at-least-once delivery with explicit ack, pending
entries list (PEL), and a dead-letter queue for poisonous messages.
"""

from streaming.bus import (
    BusError,
    MessageEnvelope,
    RedisBus,
    StreamConsumer,
    StreamProducer,
    build_bus,
)
from streaming.codec import (
    decode_envelope,
    encode_envelope,
    register_codec,
)

__all__ = [
    "BusError",
    "MessageEnvelope",
    "RedisBus",
    "StreamConsumer",
    "StreamProducer",
    "build_bus",
    "decode_envelope",
    "encode_envelope",
    "register_codec",
]
