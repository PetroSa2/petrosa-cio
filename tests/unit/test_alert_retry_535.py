"""An alert Telegram refuses is sent again instead of being lost (petrosa-cio#535)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess  # nosec B404
import sys
from collections.abc import Awaitable, Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from nats.aio.msg import Msg
from nats.aio.subscription import Subscription

from cio.core import alerts_consumer
from cio.core.alerting import telegram_channel
from cio.core.alerting.telegram_channel import TelegramChannel
from cio.core.alerts_consumer import AlertsConsumer

pytestmark = pytest.mark.asyncio

SUBJECT = "alerts.cio.fail_safe_pause"
Answer = httpx.Response | Exception
_real_sleep = asyncio.sleep


class FakeTelegram:
    """Answers from a script, then 200. ``waits`` holds every pause the sender made."""

    def __init__(self) -> None:
        self.script: list[Answer] = []
        self.always: Callable[[], Answer] | None = None
        self.limit: int | None = None
        self.hangs = False
        self.now = 0.0
        self.waits: list[float] = []
        self.calls = 0
        self.arrived: list[str] = []
        self._accepted_at: list[float] = []

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.hangs:
            await asyncio.Event().wait()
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
    assert telegram.waits == [4]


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


async def test_single_alert_survives_a_minute_of_server_errors(
    telegram: FakeTelegram,
) -> None:
    telegram.always = lambda: httpx.Response(503 if telegram.now < 60 else 200)

    assert await channel().send("x") is True
    assert telegram.arrived == ["x"]


async def test_waits_after_server_errors_grow_and_end(telegram: FakeTelegram) -> None:
    telegram.always = lambda: httpx.Response(503)

    assert await channel().send("x") is False
    assert telegram.waits == [4, 16, 64, 120]


async def test_answer_that_never_ends_is_cut_off_and_tried_again(
    telegram: FakeTelegram,
) -> None:
    """The timeout of the HTTP library is per read, so a slow trickle would hold up every later alert."""
    telegram.hangs = True

    with patch.object(telegram_channel, "TRY_SECONDS", 0.01, create=True):
        assert await asyncio.wait_for(channel().send("x"), 2) is False
    assert telegram.calls == 5


async def test_text_of_a_connection_error_is_not_logged(
    telegram: FakeTelegram, caplog: pytest.LogCaptureFixture
) -> None:
    telegram.always = lambda: httpx.ConnectError("words of the library")

    with caplog.at_level(logging.INFO):
        assert await channel().send("x") is False

    assert "exc=ConnectError" in caplog.text
    assert "words of the library" not in caplog.text


async def test_refused_text_is_not_tried_again(telegram: FakeTelegram) -> None:
    telegram.always = lambda: httpx.Response(400)

    assert await channel().send("x") is False
    assert telegram.calls == 1
    assert telegram.waits == []


async def test_given_up_alert_is_an_error_and_counted(
    telegram: FakeTelegram, caplog: pytest.LogCaptureFixture
) -> None:
    telegram.always = lambda: httpx.Response(503)

    with (
        caplog.at_level(logging.INFO),
        patch.object(alerts_consumer, "_forwarded") as forwarded,
    ):
        await AlertsConsumer(MagicMock(), "test", telegram=channel())._handle_message(
            alert("one")
        )

    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert errors == [f"alerts_consumer.forward_failed subject={SUBJECT}"]
    forwarded.add.assert_called_once_with(1, {"result": "failed"})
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


_EXPORT = """
import asyncio, json
from unittest.mock import AsyncMock, MagicMock
from opentelemetry import metrics
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from cio.core.alerts_consumer import AlertsConsumer

reader = InMemoryMetricReader()
metrics.set_meter_provider(MeterProvider(metric_readers=[reader]))

def exported():
    return {
        f"{m.name} {dict(p.attributes)}": p.value
        for r in reader.get_metrics_data().resource_metrics
        for s in r.scope_metrics
        for m in s.metrics
        if m.name.startswith("cio_alerts_consumer")
        for p in m.data.data_points
    }

async def run():
    channel = MagicMock(is_configured=True, send=AsyncMock(return_value=False))
    consumer = AlertsConsumer(AsyncMock(), "test", telegram=channel)
    await consumer.start()
    print(json.dumps(exported()))
    await consumer._handle_message(MagicMock(subject="alerts.cio.x.y", data=b"{}"))
    print(json.dumps(exported()))

asyncio.run(run())
"""


async def test_counts_reach_the_metrics_exporter_and_failed_starts_at_zero() -> None:
    """In its own process, because the metrics provider can be set only once."""
    done = subprocess.run(  # noqa: ASYNC221  # nosec B603
        [sys.executable, "-c", _EXPORT],
        env={**os.environ, "OTEL_SDK_DISABLED": "false", "OTEL_NO_AUTO_INIT": "1"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    at_start, after_one = (
        json.loads(line) for line in done.stdout.splitlines() if line.startswith("{")
    )
    failed = "cio_alerts_consumer_forwarded_total {'result': 'failed'}"
    received = "cio_alerts_consumer_received_total {'subject_prefix': 'alerts.cio'}"
    assert at_start == {failed: 0}
    assert after_one == {failed: 1, received: 1}


class FakeNats:
    """Hands messages to the callbacks with the real NATS subscription class."""

    def __init__(self) -> None:
        self.subscriptions: list[Subscription] = []
        self.connection = AsyncMock(
            is_closed=False, is_draining=False, is_reconnecting=False
        )
        self.connection._remove_sub = MagicMock()

    async def subscribe(
        self, subject: str, cb: Callable[[Msg], Awaitable[None]]
    ) -> Subscription:
        async def on_error(exc: Exception) -> None:
            raise exc

        sub = Subscription(self.connection, id=1, subject=subject, cb=cb)
        sub._start(on_error)
        self.subscriptions.append(sub)
        return sub

    def close(self) -> None:
        for sub in self.subscriptions:
            assert sub._wait_for_msgs_task is not None
            sub._wait_for_msgs_task.cancel()


def deliver(sub: Subscription, subject: str, text: str) -> None:
    data = json.dumps({"message": text}).encode()
    sub._pending_queue.put_nowait(Msg(_client=MagicMock(), subject=subject, data=data))


async def arrived(telegram: FakeTelegram, count: int) -> None:
    async with asyncio.timeout(2):
        while len(telegram.arrived) < count:
            await _real_sleep(0)


@pytest.mark.parametrize("connection_lost", [False, True])
async def test_alerts_still_waiting_at_a_stop_are_named(
    telegram: FakeTelegram, caplog: pytest.LogCaptureFixture, connection_lost: bool
) -> None:
    waiting = asyncio.Event()

    async def sleep(_seconds: float) -> None:
        waiting.set()
        await asyncio.Event().wait()

    nats = FakeNats()
    telegram.script = [too_many(30)]
    consumer = AlertsConsumer(nats, "test", telegram=channel())  # type: ignore[arg-type]
    with patch.object(asyncio, "sleep", sleep), caplog.at_level(logging.INFO):
        await consumer.start()
        sub = nats.subscriptions[0]
        for name in ("one", "two", "three"):
            deliver(sub, f"alerts.cio.fail_safe.{name}", f"text of {name}")
        await asyncio.wait_for(waiting.wait(), 2)
        nats.connection.is_closed = connection_lost

        await consumer.stop()
        nats.close()
        assert sub._wait_for_msgs_task is not None
        await asyncio.wait([sub._wait_for_msgs_task], timeout=2)

    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert sorted(errors) == [
        f"alerts_consumer.lost_at_stop subject=alerts.cio.fail_safe.{name}"
        for name in ("one", "three", "two")
    ]
    assert telegram.arrived == []
    assert "made-up" not in "".join(
        r.getMessage() for r in caplog.records if r.name.startswith("cio.")
    )


async def test_stop_with_nothing_waiting_is_silent(
    telegram: FakeTelegram, caplog: pytest.LogCaptureFixture
) -> None:
    nats = FakeNats()
    consumer = AlertsConsumer(nats, "test", telegram=channel())  # type: ignore[arg-type]
    with caplog.at_level(logging.INFO):
        await consumer.start()
        deliver(nats.subscriptions[0], SUBJECT, "sent")
        await arrived(telegram, 1)
        await consumer.stop()

    assert len(telegram.arrived) == 1
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_signals_and_new_alerts_go_on_while_an_alert_waits(
    telegram: FakeTelegram,
) -> None:
    """Uses the real NATS subscription class, which hands messages to the callbacks."""
    waiting, go_on, signal_seen = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def sleep(_seconds: float) -> None:
        waiting.set()
        await go_on.wait()

    async def on_signal(_msg: Msg) -> None:
        signal_seen.set()

    nats = FakeNats()
    telegram.script = [too_many(30)]

    with patch.object(asyncio, "sleep", sleep):
        consumer = AlertsConsumer(nats, "test", telegram=channel())  # type: ignore[arg-type]
        await consumer.start()
        signals = await nats.subscribe("signals", on_signal)
        alerts = nats.subscriptions[0]
        try:
            deliver(alerts, SUBJECT, "first")
            await asyncio.wait_for(waiting.wait(), 2)

            deliver(alerts, SUBJECT, "second")
            deliver(signals, "signals", "signal")
            await asyncio.wait_for(signal_seen.wait(), 2)
            assert telegram.arrived == []

            go_on.set()
            await arrived(telegram, 2)
        finally:
            nats.close()

    assert ["first" in t for t in telegram.arrived] == [True, False]
    assert "second" in telegram.arrived[1]
