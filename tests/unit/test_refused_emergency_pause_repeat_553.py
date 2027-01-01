"""A refused emergency pause of a ta-bot strategy is tried once more from a fresh read (petrosa-cio#553)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from cio.core.router import OutputRouter

pytestmark = pytest.mark.asyncio

URL = "http://ta-bot/api/v1/config/application"
STRATEGY = "momentum_pulse"
OTHERS = ["doji_reversal", "rsi_reversal"]
ACCEPTED = "the service accepted it."
NOT_CONFIRMED = "was not confirmed. The strategy may still be trading."
_real_sleep = asyncio.sleep


def refused(code: str) -> httpx.Response:
    return httpx.Response(
        200, json={"success": False, "error": {"code": code, "message": "no"}}
    )


def not_saved() -> httpx.Response:
    return refused("CONFIG_UNAVAILABLE")


class Services:
    """Data-manager's stored list, and ta-bot in front of it. ``answers`` refuses saves, in order."""

    def __init__(self) -> None:
        self.stored = [STRATEGY, *OTHERS]
        self.answers: list[Callable[[], httpx.Response]] = []
        self.calls: list[str] = []
        self.saves: list[dict[str, Any]] = []
        self.waits: list[float] = []
        self.meanwhile: Callable[[], None] = lambda: None
        self.fail_reads_after: int | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request.method)
        if request.method == "GET":
            reads = self.calls.count("GET")
            if self.fail_reads_after is not None and reads > self.fail_reads_after:
                return httpx.Response(500)
            listed = {"enabled_strategies": list(self.stored)}
            return httpx.Response(200, json={"success": True, "data": listed})
        body = json.loads(request.content)
        self.saves.append(body)
        if self.answers:
            return self.answers.pop(0)()
        self.stored = body["enabled_strategies"]
        return httpx.Response(200, json={"success": True})

    async def sleep(self, seconds: float) -> None:
        if seconds:
            self.waits.append(seconds)
            self.meanwhile()
        await _real_sleep(0)


@pytest.fixture
def services() -> Iterator[Services]:
    fake = Services()
    with patch.object(asyncio, "sleep", fake.sleep):
        yield fake


@pytest.fixture
def router(services: Services) -> OutputRouter:
    made = OutputRouter(
        nats_client=AsyncMock(),
        vector_client=AsyncMock(),
        ta_bot_url="http://ta-bot",
        realtime_strategies_url="http://realtime",
        cache=AsyncMock(),
    )
    made.http_client = httpx.AsyncClient(transport=httpx.MockTransport(services))
    return made


async def pause(router: OutputRouter, strategy_id: str = STRATEGY) -> list[str]:
    """Send the emergency pause and return what the person was told."""
    task = asyncio.create_task(
        router._send_ta_bot_fail_safe_pause(URL, "reason", strategy_id, "c")
    )
    await router._alert_fail_safe(task, strategy_id, "cause", "d", "c")
    nats: Any = router.nats_client
    return [
        json.loads(call.args[1])["message"]
        for call in nats.publish.await_args_list
        if call.args[0].startswith("alerts.")
    ]


async def test_a_refused_pause_is_sent_again_and_keeps_the_other_write(
    services: Services, router: OutputRouter
) -> None:
    services.answers = [not_saved]
    services.meanwhile = lambda: services.stored.remove("doji_reversal")

    [told] = await pause(router)

    assert services.calls == ["GET", "POST", "GET", "POST"]
    assert services.stored == ["rsi_reversal"]
    assert set(services.saves[1]) == set(services.saves[0])
    assert services.waits == [1.0]
    assert ACCEPTED in told


async def test_a_second_refusal_ends_it_and_is_told_once(
    services: Services, router: OutputRouter
) -> None:
    services.answers = [not_saved] * 5

    [told] = await pause(router)

    assert services.calls == ["GET", "POST", "GET", "POST"]
    assert NOT_CONFIRMED in told


async def test_a_first_save_that_was_stored_after_all_counts_as_accepted(
    services: Services, router: OutputRouter
) -> None:
    services.answers = [not_saved]
    services.meanwhile = lambda: services.stored.remove(STRATEGY)

    [told] = await pause(router)

    assert services.calls == ["GET", "POST", "GET"]
    assert ACCEPTED in told


async def test_a_failed_new_read_sends_nothing_and_is_told_once(
    services: Services, router: OutputRouter
) -> None:
    services.answers = [not_saved]
    services.fail_reads_after = 1

    [told] = await pause(router)

    assert len(services.saves) == 1
    assert NOT_CONFIRMED in told


async def test_a_repeat_never_empties_the_list(
    services: Services, router: OutputRouter
) -> None:
    services.answers = [not_saved]
    services.meanwhile = lambda: setattr(services, "stored", [STRATEGY])

    [told] = await pause(router)

    assert len(services.saves) == 1
    assert services.stored == [STRATEGY]
    assert NOT_CONFIRMED in told


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(lambda: refused("VALIDATION_ERROR"), id="validation"),
        pytest.param(lambda: refused("INTERNAL_ERROR"), id="internal"),
        pytest.param(lambda: httpx.Response(429), id="rate-limit"),
        pytest.param(lambda: httpx.Response(503), id="status"),
        pytest.param(lambda: httpx.Response(200, json={"success": False}), id="bare"),
    ],
)
async def test_other_refusals_are_not_repeated(
    services: Services, router: OutputRouter, answer: Callable[[], httpx.Response]
) -> None:
    services.answers = [answer]

    [told] = await pause(router)

    assert services.calls == ["GET", "POST"]
    assert services.waits == []
    assert NOT_CONFIRMED in told


async def test_an_accepted_pause_is_not_repeated(
    services: Services, router: OutputRouter
) -> None:
    [told] = await pause(router)

    assert services.calls == ["GET", "POST"]
    assert services.stored == OTHERS
    assert ACCEPTED in told


async def test_two_pauses_at_once_do_not_mix_their_tries(
    services: Services, router: OutputRouter
) -> None:
    services.answers = [not_saved]

    await asyncio.gather(pause(router), pause(router, "doji_reversal"))

    assert services.calls == ["GET", "POST"] * 3
    assert [save["changed_by"] for save in services.saves] == [
        f"petrosa-cio:{name}" for name in (STRATEGY, STRATEGY, "doji_reversal")
    ]
    assert services.stored == ["rsi_reversal"]


async def test_a_realtime_refusal_is_not_repeated(
    services: Services, router: OutputRouter
) -> None:
    services.answers = [not_saved]
    answer = await router._send_fail_safe_pause(
        "http://realtime/x", {"state": "paused"}, "iceberg_detector", "c", "PUT"
    )
    assert answer is False
