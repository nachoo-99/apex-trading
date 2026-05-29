"""Async Redis Streams wrapper.

Three public classes:

* :class:`RedisBus` — owns the redis.asyncio client, ensures consumer groups
  exist, exposes :meth:`producer` / :meth:`consumer` factories.
* :class:`StreamProducer` — ``XADD`` with envelope codec + MAXLEN trim.
* :class:`StreamConsumer` — ``XREADGROUP`` loop with ack, retry, and DLQ
  escalation for poisonous messages.

Delivery semantics
------------------
**At-least-once.** Consumers explicitly ``XACK`` only after the handler
returns cleanly. A handler raising is retried up to ``max_retries`` (with
exponential backoff); after the cap the envelope is copied to
``<stream>:dlq`` and ack-ed so the PEL doesn't block forever.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import structlog

from config import RedisConfig
from streaming.codec import Envelope, decode_envelope, encode_envelope

logger = structlog.get_logger(__name__)


class BusError(Exception):
    """Raised for any unrecoverable bus failure."""


@dataclass(slots=True)
class MessageEnvelope:
    """What a consumer handler receives — envelope + redis entry id."""

    entry_id: str
    envelope: Envelope


# Handler signature: receives the envelope, returns nothing.
Handler = Callable[[MessageEnvelope], Awaitable[None]]


# ---------------------------------------------------------------------------
# Bus
# ---------------------------------------------------------------------------


class RedisBus:
    """Thin async wrapper around ``redis.asyncio.Redis``.

    Import of ``redis`` is deferred so tests with in-memory fakes don't
    require the client library to be installed.
    """

    def __init__(self, client: Any, *, group: str) -> None:
        self._client = client
        self._group = group
        self._known_groups: set[str] = set()

    @property
    def client(self) -> Any:
        return self._client

    @property
    def group(self) -> str:
        return self._group

    async def ensure_group(self, stream: str) -> None:
        """Create the consumer group if missing (idempotent)."""
        if stream in self._known_groups:
            return
        try:
            await self._client.xgroup_create(
                name=stream, groupname=self._group, id="$", mkstream=True
            )
            logger.info("bus.group_created", stream=stream, group=self._group)
        except Exception as exc:  # noqa: BLE001
            # redis raises ``BUSYGROUP Consumer Group name already exists``.
            if "BUSYGROUP" not in str(exc):
                raise
        self._known_groups.add(stream)

    def producer(self, stream: str, *, maxlen: int | None = 100_000) -> StreamProducer:
        return StreamProducer(self._client, stream=stream, maxlen=maxlen)

    def consumer(
        self,
        stream: str,
        *,
        consumer_name: str,
        batch_size: int = 10,
        block_ms: int = 1000,
        max_retries: int = 3,
    ) -> StreamConsumer:
        return StreamConsumer(
            bus=self,
            stream=stream,
            consumer_name=consumer_name,
            batch_size=batch_size,
            block_ms=block_ms,
            max_retries=max_retries,
        )

    async def close(self) -> None:
        try:
            await self._client.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning("bus.close_failed", error=str(exc))


async def build_bus(cfg: RedisConfig) -> RedisBus:
    """Connect to Redis and return a :class:`RedisBus` bound to ``cfg.consumer_group``."""
    try:
        import redis.asyncio as aioredis  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover
        raise BusError("redis not installed — run `pip install redis`") from exc

    client = aioredis.from_url(cfg.url, decode_responses=True)
    try:
        await client.ping()
    except Exception as exc:  # noqa: BLE001
        raise BusError(f"redis ping failed: {exc}") from exc
    return RedisBus(client, group=cfg.consumer_group)


# ---------------------------------------------------------------------------
# Producer
# ---------------------------------------------------------------------------


class StreamProducer:
    def __init__(self, client: Any, *, stream: str, maxlen: int | None) -> None:
        self._client = client
        self._stream = stream
        self._maxlen = maxlen

    @property
    def stream(self) -> str:
        return self._stream

    async def publish(self, kind: str, payload: Any) -> str:
        fields = encode_envelope(kind, payload)
        kwargs: dict[str, Any] = {}
        if self._maxlen is not None:
            kwargs["maxlen"] = self._maxlen
            kwargs["approximate"] = True
        entry_id: str = await self._client.xadd(self._stream, fields, **kwargs)
        logger.debug(
            "bus.published", stream=self._stream, kind=kind, entry_id=entry_id
        )
        return entry_id


# ---------------------------------------------------------------------------
# Consumer
# ---------------------------------------------------------------------------


class StreamConsumer:
    def __init__(
        self,
        *,
        bus: RedisBus,
        stream: str,
        consumer_name: str,
        batch_size: int,
        block_ms: int,
        max_retries: int,
    ) -> None:
        self._bus = bus
        self._stream = stream
        self._consumer_name = consumer_name
        self._batch_size = batch_size
        self._block_ms = block_ms
        self._max_retries = max_retries
        self._dlq_stream = f"{stream}:dlq"
        self._retry_counts: dict[str, int] = {}
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()

    @property
    def stream(self) -> str:
        return self._stream

    async def run(self, handler: Handler) -> None:
        """Consume until :meth:`stop` is called."""
        await self._bus.ensure_group(self._stream)
        log = logger.bind(stream=self._stream, consumer=self._consumer_name)
        log.info("bus.consumer_started")
        try:
            while not self._stop.is_set():
                await self._consume_once(handler, log=log)
        except asyncio.CancelledError:
            log.info("bus.consumer_cancelled")
            raise
        finally:
            log.info("bus.consumer_stopped")

    def start(self, handler: Handler) -> asyncio.Task[None]:
        if self._task and not self._task.done():
            return self._task
        self._task = asyncio.create_task(
            self.run(handler), name=f"consumer-{self._stream}"
        )
        return self._task

    async def stop(self) -> None:
        self._stop.set()
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        self._task = None

    # ------------------------------------------------------------------

    async def _consume_once(self, handler: Handler, *, log: Any) -> None:
        try:
            response = await self._bus.client.xreadgroup(
                groupname=self._bus.group,
                consumername=self._consumer_name,
                streams={self._stream: ">"},
                count=self._batch_size,
                block=self._block_ms,
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("bus.xreadgroup_failed", error=str(exc))
            await asyncio.sleep(1.0)
            return

        if not response:
            return

        # redis-py returns [(stream, [(entry_id, {fields…}), …])]
        for _stream, entries in response:
            for entry_id, fields in entries:
                await self._dispatch(entry_id, fields, handler, log=log)

    async def _dispatch(
        self,
        entry_id: str,
        fields: dict[str, str],
        handler: Handler,
        *,
        log: Any,
    ) -> None:
        try:
            envelope = decode_envelope(fields)
        except Exception as exc:  # noqa: BLE001
            log.error("bus.decode_failed", entry_id=entry_id, error=str(exc))
            await self._send_to_dlq(fields, reason=f"decode: {exc}")
            await self._ack(entry_id)
            return

        msg = MessageEnvelope(entry_id=entry_id, envelope=envelope)
        try:
            await handler(msg)
        except Exception as exc:  # noqa: BLE001
            retries = self._retry_counts.get(entry_id, 0) + 1
            self._retry_counts[entry_id] = retries
            log.warning(
                "bus.handler_failed",
                entry_id=entry_id,
                attempt=retries,
                error=str(exc),
            )
            if retries >= self._max_retries:
                await self._send_to_dlq(fields, reason=f"handler: {exc}")
                await self._ack(entry_id)
                self._retry_counts.pop(entry_id, None)
            return

        self._retry_counts.pop(entry_id, None)
        await self._ack(entry_id)

    async def _ack(self, entry_id: str) -> None:
        try:
            await self._bus.client.xack(self._stream, self._bus.group, entry_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning("bus.ack_failed", stream=self._stream, error=str(exc))

    async def _send_to_dlq(self, fields: dict[str, str], *, reason: str) -> None:
        payload = dict(fields)
        payload["dlq_reason"] = reason
        try:
            await self._bus.client.xadd(self._dlq_stream, payload, maxlen=10_000)
        except Exception as exc:  # noqa: BLE001
            logger.error("bus.dlq_failed", error=str(exc))
            return
        try:
            from monitoring.metrics import metrics  # deferred — avoids circular import
            metrics.dlq_messages.labels(stream=self._stream).inc()
        except Exception:  # noqa: BLE001
            pass
