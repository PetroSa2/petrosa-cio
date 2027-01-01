"""An alert Telegram refuses is sent again instead of being lost (petrosa-cio#535)."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from nats.aio.msg import Msg
from nats.aio.subscription import Subscription

from cio.core.alerting.telegram_channel import TelegramChannel
from cio.core.alerts_consumer import AlertsConsumer, _forwarded

pytestmark = pytest.mark.asyncio

SUBJECT = "alerts.cio.fail_safe_pause"
Answer = httpx.Response | Exception


class FakeTelegram:
    """Answers from a script, then 200. ``waits`` holds every pause the sender made."""

    def __init__(self) -> None:
        self.script: list[Answer] = []
        self.always: Callable[[], Answer] | None = None
        self.limit: int | None = None
        self.now = 0.0
        self.waits: list[float] = []
        self.calls = 0
        self.arrived: list[str] = []
        self._accepted_at: list[float] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        answer = self._answer()
        if isinstance(answer, Exception):
            raise answer
        if answer.status_code == 200:
            self.arrived.append(json.loads(request.content)["text"])
        return answer

    def _answer(self) -> Answer:
        if self.always is not None:
            return self.always()
        if self.script:
            return self.script.pop(0)
        if self.limit is not None:
            recent = [t for t in self._accepted_at if self.now - t < 60]
            if len(recent) >= self.limit:
                return too_many(int(60 - (self.now - recent[0])) + 1)
            self._accepted_at.append(self.now)
        return httpx.Response(200)

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


def too_many(retry_after: Any) -> httpx.Response:
    return httpx.Response(
        429, json={"ok": False, "parameters": {"retry_after": retry_after}}
    )


@pytest.fixture
def telegram() -> Iterator[FakeTelegram]:
    fake = FakeTelegram()
    real_client = httpx.AsyncClient

    def client(**kwargs: Any) -> httpx.AsyncClient:
        return real_client(transport=httpx.MockTransport(fake.handle), **kwargs)

    with (
        patch.object(httpx, "AsyncClient", client),
        patch.object(asyncio, "sleep", fake.sleep),
    ):
        yield fake


def channel() -> TelegramChannel:
    return TelegramChannel(bot_token="made-up", chat_id="1")


def alert(strategy: str) -> Any:
    msg = MagicMock()
    msg.subject = SUBJECT
    msg.data = json.dumps({"message": f"paused {strategy}."}).encode()
    return msg


async def test_forty_alerts_all_arrive_through_a_limit(telegram: FakeTelegram) -> None:
    telegram.limit = 20
    consumer = AlertsConsumer(MagicMock(), "test", telegram=channel())

    for n in range(40):
        await consumer._handle_message(alert(f"strategy_{n}"))

    assert len(telegram.arrived) == 40
    for n, text in enumerate(telegram.arrived):
        assert f"paused strategy_{n}." in text


async def test_waits_as_long_as_telegram_asks(telegram: FakeTelegram) -> None:
    telegram.script = [too_many(17)]

    assert await channel().send("x") is True
    assert telegram.waits == [17]


async def test_wait_and_tries_have_an_upper_limit(telegram: FakeTelegram) -> None:
    telegram.always = lambda: too_many(86400)

    assert await channel().send("x") is False
    assert telegram.calls == 5
    assert telegram.waits == [120] * 4


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(429, text="no json"),
        httpx.Response(429, json=[]),
        httpx.Response(429, json={"parameters": None}),
        too_many("soon"),
        too_many(-3),
        too_many(0),
    ],
)
async def test_limit_without_a_usable_wait_is_still_tried_again(
    telegram: FakeTelegram, answer: httpx.Response
) -> None:
    telegram.script = [answer]

    assert await channel().send("x") is True
    assert telegram.waits == [2]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.ReadTimeout("slow"),
        httpx.ConnectTimeout("slow"),
        httpx.ConnectError("refused"),
        httpx.Response(500),
        httpx.Response(502),
    ],
)
async def test_passing_fault_is_tried_again(
    telegram: FakeTelegram, answer: Answer
) -> None:
    telegram.script = [answer]

    assert await channel().send("x") is True
    assert telegram.calls == 2


async def test_refused_text_is_not_tried_again(telegram: FakeTelegram) -> None:
    telegram.always = lambda: httpx.Response(400)

    assert await channel().send("x") is False
    assert telegram.calls == 1
    assert telegram.waits == []


async def test_given_up_alert_is_an_error_and_counted(
    telegram: FakeTelegram, caplog: pytest.LogCaptureFixture
) -> None:
    telegram.always = lambda: httpx.Response(503)
    failed = _forwarded.labels(result="failed")
    before = failed._value.get()

    with caplog.at_level(logging.INFO):
        await AlertsConsumer(MagicMock(), "test", telegram=channel())._handle_message(
            alert("one")
        )

    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert errors == [f"alerts_consumer.forward_failed subject={SUBJECT}"]
    assert failed._value.get() == before + 1
    assert "made-up" not in "".join(
        r.getMessage() for r in caplog.records if r.name.startswith("cio.")
    )


async def test_without_a_chat_nothing_is_reported_as_given_up(
    caplog: pytest.LogCaptureFixture,
) -> None:
    consumer = AlertsConsumer(
        MagicMock(), "test", telegram=TelegramChannel(bot_token="", chat_id="")
    )
    with caplog.at_level(logging.INFO):
        await consumer._handle_message(alert("one"))

    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


async def test_signals_and_new_alerts_go_on_while_an_alert_waits(
    telegram: FakeTelegram,
) -> None:
    """Uses the real NATS subscription class, which hands messages to the callbacks."""
    waiting, go_on, signal_seen = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def sleep(_seconds: float) -> None:
        waiting.set()
        await go_on.wait()

    async def on_error(exc: Exception) -> None:
        raise exc

    subscriptions: list[Subscription] = []

    async def subscribe(
        subject: str, cb: Callable[[Msg], Awaitable[None]]
    ) -> Subscription:
        sub = Subscription(AsyncMock(), id=1, subject=subject, cb=cb)
        sub._start(on_error)
        subscriptions.append(sub)
        return sub

    async def on_signal(_msg: Msg) -> None:
        signal_seen.set()

    def deliver(sub: Subscription, subject: str, text: str) -> None:
        msg = Msg(
            _client=MagicMock(),
            subject=subject,
            data=json.dumps({"message": text}).encode(),
        )
        sub._pending_queue.put_nowait(msg)

    nats = MagicMock()
    nats.subscribe = subscribe
    telegram.script = [too_many(30)]

    with patch.object(asyncio, "sleep", sleep):
        await AlertsConsumer(nats, "test", telegram=channel()).start()
        signals = await subscribe("signals", on_signal)
        alerts = subscriptions[0]
        try:
            deliver(alerts, SUBJECT, "first")
            await asyncio.wait_for(waiting.wait(), 2)

            deliver(alerts, SUBJECT, "second")
            deliver(signals, "signals", "signal")
            await asyncio.wait_for(signal_seen.wait(), 2)
            assert telegram.arrived == []

            go_on.set()
            await asyncio.wait_for(alerts._pending_queue.join(), 2)
        finally:
            for sub in subscriptions:
                assert sub._wait_for_msgs_task is not None
                sub._wait_for_msgs_task.cancel()

    assert ["first" in t for t in telegram.arrived] == [True, False]
    assert "second" in telegram.arrived[1]
