"""Telegram notification channel for operator alerts (petrosa_k8s#810)."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

logger = logging.getLogger(__name__)

_TELEGRAM_API = "https://api.telegram.org/bot{token}/sendMessage"
MAX_TRIES = 5
MAX_WAIT_SECONDS = 120
TRY_SECONDS = 30


class TelegramChannel:
    """Best-effort Telegram notifier using the Bot HTTP API.

    Reads ``TELEGRAM_BOT_TOKEN`` and ``TELEGRAM_CHAT_ID`` from the
    environment. When either is absent the channel degrades gracefully:
    :meth:`send` returns ``False`` and logs a single INFO line so the
    caller can distinguish "not configured" from a real failure.
    """

    def __init__(
        self,
        bot_token: str | None = None,
        chat_id: str | None = None,
    ) -> None:
        self._bot_token = bot_token or os.getenv("TELEGRAM_BOT_TOKEN", "")
        self._chat_id = chat_id or os.getenv("TELEGRAM_CHAT_ID", "")
        self._limit_ends = 0.0

    @property
    def is_configured(self) -> bool:
        return bool(self._bot_token and self._chat_id)

    async def send(
        self,
        text: str,
        extra: dict[str, Any] | None = None,
        between_tries: Callable[[], Awaitable[None]] | None = None,
    ) -> bool:
        """Send *text* to the configured chat. Returns True on HTTP 200.

        Tries again after a 429 (waiting as long as Telegram asks), a 5xx, a timeout or a connection error. The
        caller waits meanwhile, so messages behind this one do not run into the same limit. It gives up after
        ``MAX_TRIES`` tries of at most ``TRY_SECONDS`` with waits of at most ``MAX_WAIT_SECONDS`` between them:
        630 seconds in all, and up to ``MAX_WAIT_SECONDS`` more when Telegram's limit ended the message before.

        ``between_tries`` runs after each wait, before the next try: something more urgent can go out there.

        Never raises — all exceptions are caught, logged, and returned as
        ``False`` so the caller's subscribe loop stays alive.
        """
        if not self.is_configured:
            logger.info(
                "telegram_channel.skipped: "
                "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set"
            )
            return False

        url = _TELEGRAM_API.format(token=self._bot_token)
        payload: dict[str, Any] = {
            "chat_id": self._chat_id,
            "text": text,
            "parse_mode": "HTML",
        }
        for attempt in range(1, MAX_TRIES + 1):
            while (rest := self._limit_ends - time.monotonic()) > 0:
                await asyncio.sleep(rest)
                if between_tries is not None:
                    await between_tries()
            wait = min(4.0**attempt, MAX_WAIT_SECONDS)
            try:
                # The timeout of the HTTP library is per read: a slow trickle would never end.
                async with (
                    asyncio.timeout(TRY_SECONDS),
                    httpx.AsyncClient(timeout=10.0) as client,
                ):
                    resp = await client.post(url, json=payload)
            except (httpx.TransportError, TimeoutError) as exc:
                failure = f"exc={type(exc).__name__}"
            except Exception as exc:  # noqa: BLE001
                logger.warning("telegram_send_error exc=%s", exc)
                return False
            else:
                if resp.status_code == 200:
                    return True
                failure = f"status={resp.status_code} body={resp.text[:200]}"
                if resp.status_code == 429:
                    wait = _named_wait(resp) or wait
                elif resp.status_code < 500:
                    break
            if attempt < MAX_TRIES:
                logger.warning(
                    "telegram_send_retry attempt=%s wait_s=%s %s",
                    attempt,
                    wait,
                    failure,
                )
                await asyncio.sleep(wait)
                if between_tries is not None:
                    await between_tries()
            elif failure.startswith("status=429"):
                # This message waits no longer, but the limit holds for the next one too.
                self._limit_ends = time.monotonic() + wait
        logger.warning("telegram_send_failed %s", failure)
        return False


def _named_wait(resp: httpx.Response) -> float | None:
    """The seconds Telegram asks to wait, at most ``MAX_WAIT_SECONDS``; None when it names none."""
    try:
        seconds = resp.json()["parameters"]["retry_after"]
    except (ValueError, KeyError, TypeError):
        return None
    if not isinstance(seconds, int | float) or not seconds > 0:
        return None
    return float(min(seconds, MAX_WAIT_SECONDS))
