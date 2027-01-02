"""An alert about an emergency pause goes out before the other alerts that wait (petrosa-cio#546)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pytest
import pytest_asyncio
from nats.aio.msg import Msg

from cio.core import alerts_consumer
from cio.core.alerting import telegram_channel
from cio.core.alerting.fr66_alerts import cio_action_subject
from cio.core.alerting.telegram_channel import TelegramChannel
from cio.core.alerts_consumer import AlertsConsumer

pytestmark = pytest.mark.asyncio

OTHER = "alerts.tradeengine.persist_failed.BTCUSDT"
SECONDS = 2


class World:
    """Telegram, a clock that only waits move, and one NATS subscription in front of the real consumer."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.tries: list[tuple[str, float]] = []
        self.arrived: list[str] = []
        self.answer: Callable[[str], httpx.Response] = lambda _: httpx.Response(200)
        self.during_try: Callable[[str], None] = lambda _: None
        self.during_wait: Callable[[], None] = lambda: None
        self.go_on = asyncio.Event()
        self.go_on.set()
        self.queue: asyncio.Queue[Msg] = asyncio.Queue()
        self.pumps: list[asyncio.Task[None]] = []
        self.consumer = AlertsConsumer(
            self,  # type: ignore[arg-type]
            "test",
            telegram=TelegramChannel(bot_token="made-up", chat_id="1"),
        )

    async def subscribe(
        self, _subject: str, cb: Callable[[Msg], Awaitable[None]]
    ) -> Any:
        """As NATS does it: the next message only when the callback has returned."""
        queue: asyncio.Queue[Msg] = asyncio.Queue()
        self.queue = queue

        async def pump() -> None:
            while True:
                await cb(await queue.get())

        task = asyncio.create_task(pump())
        self.pumps.append(task)

        async def unsubscribe() -> None:
            task.cancel()

        return SimpleNamespace(_pending_queue=queue, unsubscribe=unsubscribe)

    def deliver(self, subject: str, text: str) -> None:
        self.deliver_raw(subject, json.dumps({"message": f"[{text}]"}).encode())

    def deliver_raw(self, subject: str, data: bytes) -> None:
        self.queue.put_nowait(Msg(_client=MagicMock(), subject=subject, data=data))

    async def telegram(self, request: httpx.Request) -> httpx.Response:
        found = re.search(r"\[(\w+)\]$", json.loads(request.content)["text"])
        assert found is not None
        name = found.group(1)
        self.tries.append((name, self.now))
        self.during_try(name)
        await _real_sleep(0)
        await self.go_on.wait()
        answer = self.answer(name)
        if answer.status_code == 200:
            self.arrived.append(name)
        return answer

    async def sleep(self, seconds: float) -> None:
        self.during_wait()
        await _real_sleep(0)
        self.now += seconds

    async def until(self, done: Callable[[], bool]) -> None:
        end = time.perf_counter() + SECONDS
        while not done():
            assert time.perf_counter() < end, (self.arrived, self.tries[-5:])
            await _real_sleep(0)


_real_sleep = asyncio.sleep


def emergency(strategy: str) -> str:
    return cio_action_subject("fail_safe", strategy)


def limited(seconds: int) -> httpx.Response:
    return httpx.Response(429, json={"parameters": {"retry_after": seconds}})


@pytest_asyncio.fixture
async def world() -> AsyncIterator[World]:
    fake = World()
    client = httpx.AsyncClient

    def faked(**kwargs: Any) -> httpx.AsyncClient:
        return client(transport=httpx.MockTransport(fake.telegram), **kwargs)

    with (
        patch.object(httpx, "AsyncClient", faked),
        patch.object(asyncio, "sleep", fake.sleep),
        patch.object(
            telegram_channel,
            "time",
            SimpleNamespace(monotonic=lambda: fake.now),
            create=True,
        ),
    ):
        yield fake
        for task in fake.pumps:
            task.cancel()


async def test_an_emergency_alert_passes_a_hundred_waiting_ones(world: World) -> None:
    world.go_on.clear()
    await world.consumer.start()

    world.deliver(OTHER, "o0")
    await world.until(lambda: bool(world.tries))
    for n in range(1, 101):
        world.deliver(OTHER, f"o{n}")
    world.deliver(emergency("a"), "urgent")
    for _ in range(300):
        await _real_sleep(0)
    world.go_on.set()
    await world.until(lambda: len(world.arrived) == 102)
    await world.consumer.stop()

    assert world.arrived[:2] == ["o0", "urgent"]
    assert [n for n in world.arrived if n != "urgent"] == [f"o{n}" for n in range(101)]


@pytest.mark.parametrize("when", ["try", "wait"])
async def test_a_refused_alert_holds_an_emergency_alert_back_for_one_try_and_one_wait(
    world: World, when: str
) -> None:
    world.answer = lambda name: httpx.Response(200 if name == "urgent" else 503)
    left = ["urgent"]

    def call() -> None:
        if left:
            world.deliver(emergency("a"), left.pop())

    if when == "try":
        world.during_try = lambda _: call()
    else:
        world.during_wait = call
    await world.consumer.start()
    world.deliver(OTHER, "refused")
    await world.until(lambda: len(world.tries) == 6)
    await world.consumer.stop()

    assert [name for name, _ in world.tries] == ["refused", "urgent"] + ["refused"] * 4
    assert world.tries[1][1] - world.tries[0][1] == 4


async def test_each_kind_keeps_its_order_and_each_alert_goes_out_once(
    world: World,
) -> None:
    refused = {"o1", "u1"}

    def answer(name: str) -> httpx.Response:
        if name in refused:
            refused.remove(name)
            return httpx.Response(503)
        return httpx.Response(200)

    world.answer = answer
    await world.consumer.start()
    for n in range(6):
        world.deliver(OTHER, f"o{n}")
        world.deliver(emergency(f"s{n}"), f"u{n}")
    await world.until(lambda: len(world.arrived) == 12)
    await world.consumer.stop()

    assert [n for n in world.arrived if n[0] == "o"] == [f"o{n}" for n in range(6)]
    assert [n for n in world.arrived if n[0] == "u"] == [f"u{n}" for n in range(6)]


@pytest.mark.parametrize("first", ["other", "urgent"])
async def test_nothing_is_sent_before_the_wait_telegram_named_is_over(
    world: World, first: str
) -> None:
    """Also after the last try of an alert, when that alert itself waits no longer."""
    subject = {"other": OTHER, "urgent": emergency("a")}
    second = "urgent" if first == "other" else "other"
    world.answer = lambda name: limited(50) if name == "first" else httpx.Response(200)
    await world.consumer.start()
    world.deliver(subject[first], "first")
    await world.until(lambda: len(world.tries) == 5)
    world.deliver(subject[second], "second")
    await world.until(lambda: world.arrived == ["second"])
    await world.consumer.stop()

    times = [at for _, at in world.tries]
    assert all(later - at >= 50 for at, later in zip(times, times[1:], strict=False))


async def test_an_emergency_alert_passes_one_that_waits_for_an_older_limit(
    world: World,
) -> None:
    world.answer = lambda name: limited(50) if name == "first" else httpx.Response(200)
    await world.consumer.start()
    world.deliver(OTHER, "first")
    world.deliver(OTHER, "second")
    await world.until(lambda: len(world.tries) == 5)
    world.during_wait = lambda: (
        None if world.arrived else world.deliver(emergency("a"), "urgent")
    )
    await world.until(lambda: len(world.arrived) == 2)
    await world.consumer.stop()
    assert world.arrived == ["urgent", "second"]


async def test_a_given_up_alert_without_a_limit_does_not_hold_back_the_next(
    world: World,
) -> None:
    world.answer = lambda name: httpx.Response(503 if name == "first" else 200)
    await world.consumer.start()
    world.deliver(OTHER, "first")
    world.deliver(OTHER, "second")
    await world.until(lambda: world.arrived == ["second"])
    await world.consumer.stop()
    assert world.tries[-1][1] == world.tries[-2][1]


async def test_an_old_limit_does_not_hold_back_a_later_alert(world: World) -> None:
    world.answer = lambda name: limited(50) if name == "first" else httpx.Response(200)
    await world.consumer.start()
    world.deliver(OTHER, "first")
    await world.until(lambda: len(world.tries) == 5)
    for _ in range(20):
        await _real_sleep(0)
    world.now += 3600
    before = world.now
    world.deliver(emergency("a"), "urgent")
    await world.until(lambda: world.arrived == ["urgent"])
    await world.consumer.stop()
    assert world.now == before


async def test_alerts_of_both_kinds_that_wait_at_a_stop_are_named(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    hanging = asyncio.Event()

    async def hang(_seconds: float) -> None:
        hanging.set()
        await asyncio.Event().wait()

    world.answer = lambda _: httpx.Response(503)
    with (
        patch.object(asyncio, "sleep", hang),
        patch.object(alerts_consumer, "_forwarded") as forwarded,
        caplog.at_level(logging.INFO),
    ):
        await world.consumer.start()
        world.deliver(OTHER + ".sent", "a")
        await asyncio.wait_for(hanging.wait(), SECONDS)
        world.deliver(OTHER, "b")
        world.deliver(emergency("c"), "c")
        await asyncio.wait_for(world.consumer.stop(), SECONDS)

    errors = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert sorted(errors) == sorted(
        f"alerts_consumer.lost_at_stop subject={subject}"
        for subject in (OTHER + ".sent", OTHER, emergency("c"))
    )
    failed = [c for c in forwarded.add.call_args_list if c.args[0] == 1]
    assert len(failed) == 3


async def test_a_stop_does_not_wait_without_end_for_a_send_that_ignores_it(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    sending = asyncio.Event()
    end = asyncio.Event()

    async def ignores_the_first_cancel(*_: Any, **__: Any) -> bool:
        sending.set()
        try:
            await end.wait()
        except asyncio.CancelledError:
            await end.wait()
        return True

    with (
        patch.object(TelegramChannel, "send", ignores_the_first_cancel),
        patch.object(alerts_consumer, "STOP_SECONDS", 0.05, create=True),
    ):
        await world.consumer.start()
        world.deliver(OTHER, "a")
        await asyncio.wait_for(sending.wait(), SECONDS)
        world.deliver(emergency("b"), "b")
        await asyncio.wait_for(world.consumer.stop(), SECONDS)

    assert [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR] == [
        "alerts_consumer.sender_not_stopped",
        f"alerts_consumer.lost_at_stop subject={emergency('b')}",
    ]


async def test_a_second_start_after_a_reconnect_keeps_one_sender(world: World) -> None:
    world.go_on.clear()
    await world.consumer.start()
    world.deliver(OTHER, "before")
    await world.until(lambda: bool(world.tries))
    await world.consumer.start()
    world.deliver(OTHER, "after")
    for _ in range(50):
        await _real_sleep(0)
    assert [name for name, _ in world.tries] == ["before"]

    world.go_on.set()
    await world.until(lambda: len(world.arrived) == 2)
    await world.consumer.stop()
    assert world.arrived == ["before", "after"]


@pytest.mark.parametrize("data", [b"\xff", b"[1]", b'{"severity": 5}', b"[" * 100_000])
async def test_an_alert_that_cannot_be_read_does_not_stop_the_later_ones(
    world: World, data: bytes
) -> None:
    await world.consumer.start()
    world.deliver_raw(OTHER, data)
    world.deliver(OTHER, "later")
    await world.until(lambda: world.arrived == ["later"])
    await world.consumer.stop()
