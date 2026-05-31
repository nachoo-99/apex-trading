"""Telegram (+ log-based fallback) notifier.

The notifier is a thin wrapper around Telegram's bot API. It's called
from the risk circuit breaker (``on_trip``), the reconciler (drift
detected) and the learning loop (model degradation).

``TelegramNotifier`` is always construct-safe — even without credentials
it can be instantiated, but :meth:`send` becomes a no-op that logs the
event. This matches the fault-tolerance rule that notifications MUST
NOT block trading when the channel is down.
"""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog

if TYPE_CHECKING:
    from config.settings import NotificationsConfig

logger = structlog.get_logger(__name__)


@dataclass(slots=True)
class NotificationResult:
    sent: bool
    channel: str
    reason: str = ""


class TelegramNotifier:
    def __init__(self, cfg: NotificationsConfig) -> None:
        self._cfg = cfg
        t = cfg.telegram
        self._enabled = t.enabled and bool(t.bot_token.get_secret_value()) and bool(t.chat_id)
        self._bot_token = t.bot_token.get_secret_value()
        self._chat_id = t.chat_id
        # URL is constructed inline at send-time — never stored — to avoid
        # leaking the bot token via URL-bearing exception messages in logs.

    @property
    def enabled(self) -> bool:
        return self._enabled

    async def send(self, text: str, *, critical: bool = False) -> NotificationResult:
        if not self._enabled:
            logger.info("notifier.skipped", reason="not_configured", text=text[:160])
            return NotificationResult(
                sent=False, channel="telegram", reason="not_configured"
            )

        try:
            import aiohttp  # type: ignore[import-not-found]
        except Exception as exc:
            logger.warning("notifier.aiohttp_missing", error=str(exc))
            return NotificationResult(
                sent=False, channel="telegram", reason="aiohttp_missing"
            )

        payload = {
            "chat_id": self._chat_id,
            "text": ("\U0001f6a8 " if critical else "") + text,
            "disable_web_page_preview": True,
        }
        try:
            url = f"https://api.telegram.org/bot{self._bot_token}/sendMessage"
            timeout = aiohttp.ClientTimeout(total=8)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(url, json=payload) as resp:
                    body = await resp.text()
                    if resp.status >= 400:
                        logger.warning(
                            "notifier.telegram_error",
                            status=resp.status,
                            body=body[:200],
                        )
                        return NotificationResult(
                            sent=False,
                            channel="telegram",
                            reason=f"http_{resp.status}",
                        )
        except Exception as exc:  # noqa: BLE001
            # Log only the exception type — str(exc) on aiohttp errors can
            # include the request URL which carries the bot token.
            logger.warning("notifier.telegram_failed", error=type(exc).__name__)
            return NotificationResult(
                sent=False, channel="telegram", reason=type(exc).__name__
            )

        return NotificationResult(sent=True, channel="telegram")

    def fire_and_forget(self, text: str, *, critical: bool = False) -> None:
        """Schedule :meth:`send` without awaiting — used from sync callbacks."""
        if not self._enabled:
            logger.info("notifier.skipped", reason="not_configured", text=text[:160])
            return
        with contextlib.suppress(RuntimeError):
            loop = asyncio.get_running_loop()
            loop.create_task(self.send(text, critical=critical))
