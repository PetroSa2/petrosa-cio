"""NATS alerts.> consumer — routes operator alerts to Telegram (petrosa_k8s#810 / AC4.1b).

Subscribes to the ``alerts.>`` subject tree, which captures every alert
family published across the Petrosa ecosystem:

* ``alerts.tradeengine.persist_failed.<symbol>``
* ``alerts.credentials.expiring.<id>``
* ``alerts.evaluator.unhealthy.<subsystem>``
* ``alerts.cio.<action>.<strategy_id>``
* ``alerts.drawdown.breach.<strategy_id>``

Each matching message is decoded as JSON, formatted as a human-readable
Telegram notification, and forwarded best-effort via
:class:`cio.core.alerting.telegram_channel.TelegramChannel`. Failures
are logged and counted but never raised — the NATS subscriber must not
crash due to a Telegram hiccup. One task sends the alerts, one after the
other: first every alert about an emergency pause, then the oldest of the
others. An emergency alert also goes out between two tries of another alert.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from typing import TYPE_CHECKING

from cio.core.alerting.telegram_channel import TelegramChannel
from cio.core.metrics import meter, nats_metrics_callback

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from nats.aio.client import Client as NATS
    from nats.aio.msg import Msg

logger = logging.getLogger(__name__)

ALERTS_SUBJECT_PATTERN = "alerts.>"
_EMERGENCY_PREFIX = "alerts.cio.fail_safe."
STOP_SECONDS = 5

_received = meter.create_counter(
    "cio_alerts_consumer_received_total",
    description="Total alerts.> messages received by the CIO alerts consumer (attribute: subject_prefix)",
)
_forwarded = meter.create_counter(
    "cio_alerts_consumer_forwarded_total",
    description="Total alerts.> messages forwarded (or attempted) to Telegram (attribute: result)",
)


def _subject_prefix(subject: str) -> str:
    """First two tokens of subject for metric label cardinality control."""
    parts = subject.split(".")
    return ".".join(parts[:2]) if len(parts) >= 2 else subject


def _format_telegram_message(subject: str, payload: dict) -> str:
    severity = payload.get("severity", "unknown").upper()
    category = payload.get("category", subject)
    message = payload.get("message", "(no message)")
    timestamp = payload.get("timestamp", "")
    ts_line = f"\n<i>{timestamp}</i>" if timestamp else ""
    return (
        f"<b>[PETROSA ALERT] {severity}</b>\n"
        f"<b>Subject:</b> <code>{subject}</code>\n"
        f"<b>Category:</b> {category}\n"
        f"{message}{ts_line}"
    )


class AlertsConsumer:
    """NATS subscriber on ``alerts.>`` that forwards to Telegram.

    Follows the same lifecycle contract as
    :class:`cio.core.evaluator_subscriber.EvaluatorSubscriber`:
    ``start()`` creates the NATS subscription, ``stop()`` unsubscribes
    cleanly. Both are idempotent on repeated calls.
    """

    def __init__(
        self,
        nats_client: NATS,
        environment: str,
        telegram: TelegramChannel | None = None,
        meter_provider=None,
    ) -> None:
        self._nc = nats_client
        self._environment = environment
        self._meter_provider = meter_provider
        self._telegram = telegram if telegram is not None else TelegramChannel()
        self._subscription = None
        self._urgent: deque[Msg] = deque()
        self._others: deque[Msg] = deque()
        self._arrived = asyncio.Event()
        self._sender: asyncio.Task[None] | None = None

    async def start(self) -> None:
        # Exported from the start, so that "none failed" differs from "no data".
        _forwarded.add(0, {"result": "failed"})
        self._subscription = await self._nc.subscribe(
            ALERTS_SUBJECT_PATTERN,
            cb=nats_metrics_callback(
                self._take,
                environment=self._environment,
                meter_provider=self._meter_provider,
            ),
        )
        # Started again after a reconnect: the sender still runs.
        if self._sender is None or self._sender.done():
            self._sender = asyncio.create_task(self._send_all())
        if not self._telegram.is_configured:
            logger.warning(
                "alerts_consumer: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set — "
                "alerts.> messages will be received but NOT forwarded to Telegram"
            )
        logger.info(
            "alerts_consumer_started subject=%s telegram_configured=%s",
            ALERTS_SUBJECT_PATTERN,
            self._telegram.is_configured,
        )

    async def stop(self) -> None:
        if self._subscription is not None:
            try:
                await self._subscription.unsubscribe()
            except Exception as exc:  # noqa: BLE001
                logger.warning("alerts_consumer.unsubscribe_failed exc=%s", exc)
            # The client has no public way to read what it still holds for a subscription.
            waiting = self._subscription._pending_queue
            while not waiting.empty():
                self._lost_at_stop(waiting.get_nowait().subject)
            self._subscription = None
        if self._sender is not None:
            self._sender.cancel()
            # Once stopped, it has named the alert it was sending.
            done, _ = await asyncio.wait([self._sender], timeout=STOP_SECONDS)
            if not done:
                logger.error("alerts_consumer.sender_not_stopped")
            self._sender = None
        for waiting_here in (self._urgent, self._others):
            while waiting_here:
                self._lost_at_stop(waiting_here.popleft().subject)

    async def _take(self, msg: Msg) -> None:
        urgent = msg.subject.startswith(_EMERGENCY_PREFIX)
        (self._urgent if urgent else self._others).append(msg)
        self._arrived.set()

    async def _send_all(self) -> None:
        while True:
            await self._send_urgent()
            if self._others:
                await self._handle_message(
                    self._others.popleft(), between_tries=self._send_urgent
                )
            else:
                self._arrived.clear()
                await self._arrived.wait()

    async def _send_urgent(self) -> None:
        while self._urgent:
            await self._handle_message(self._urgent.popleft())

    def _lost_at_stop(self, subject: str) -> None:
        if self._telegram.is_configured:
            _forwarded.add(1, {"result": "failed"})
            logger.error("alerts_consumer.lost_at_stop subject=%s", subject)

    async def _handle_message(
        self, msg: Msg, between_tries: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        subject = msg.subject
        _received.add(1, {"subject_prefix": _subject_prefix(subject)})

        try:
            text = _format_telegram_message(subject, json.loads(msg.data.decode()))
        except Exception as exc:  # noqa: BLE001 — would end the task that sends every alert
            logger.warning(
                "alerts_consumer.parse_error subject=%s error=%s", subject, exc
            )
            _forwarded.add(1, {"result": "parse_error"})
            return

        try:
            ok = await self._telegram.send(text, between_tries=between_tries)
        except asyncio.CancelledError:
            self._lost_at_stop(subject)
            raise
        except Exception as exc:  # noqa: BLE001 — never crash the subscription loop
            logger.warning(
                "alerts_consumer.telegram_raised subject=%s exc=%s", subject, exc
            )
            ok = False
        result = "ok" if ok else "failed"
        _forwarded.add(1, {"result": result})
        if ok:
            logger.info("alerts_consumer.forwarded subject=%s", subject)
        else:
            # Given up for good; without a configured chat there was nothing to give up.
            level = logging.ERROR if self._telegram.is_configured else logging.WARNING
            logger.log(level, "alerts_consumer.forward_failed subject=%s", subject)
