"""A person is told about every emergency pause CIO sends (petrosa-cio#531)."""

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from cio.apps.nurse.enforcer import NurseEnforcer
from cio.core.alerts_consumer import AlertsConsumer
from cio.core.router import FAIL_SAFE_ALERT_REPEAT_SECONDS, OutputRouter
from cio.models import DecisionResult, TriggerContext

TA = "momentum_pulse"
REALTIME = "iceberg_detector"
NOT_CONFIRMED = "was not confirmed. The strategy may still be trading."
ACCEPTED = "the service accepted it."


class Target:
    """Ta-bot, realtime-strategies and data-manager behind one client; records every write."""

    def __init__(self) -> None:
        self.answer: Any = httpx.Response(200, json={"success": True})
        self.hold: asyncio.Event | None = None
        self.writes: list[tuple[str, str, dict[str, Any]]] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            listed = {"enabled_strategies": [TA, "doji_reversal", "rsi_reversal"]}
            return httpx.Response(200, json={"success": True, "data": listed})
        self.writes.append(
            (request.method, str(request.url), json.loads(request.content))
        )
        if self.hold is not None:
            await self.hold.wait()
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


@pytest.fixture
def target(monkeypatch: pytest.MonkeyPatch) -> Target:
    monkeypatch.setenv("DRY_RUN", "false")
    return Target()


@pytest.fixture
def router(target: Target) -> OutputRouter:
    made = OutputRouter(
        nats_client=AsyncMock(),
        vector_client=AsyncMock(),
        ta_bot_url="http://ta-bot",
        realtime_strategies_url="http://realtime",
        cache=AsyncMock(),
    )
    made.http_client = httpx.AsyncClient(transport=httpx.MockTransport(target))
    return made


def _context(strategy_id: str) -> Any:
    context = MagicMock(spec=TriggerContext)
    context.strategy_id = strategy_id
    context.decision_id = "decision"
    context.correlation_id = "correlation-7"
    context.trigger_payload = {"symbol": "BTCUSDT"}
    return context


async def _settle() -> None:
    for _ in range(50):
        await asyncio.sleep(0)


async def _crash(router: OutputRouter, strategy_id: str) -> DecisionResult:
    """The real way in: an error escapes the decision step and the enforcer answers FAIL_SAFE."""
    orchestrator = MagicMock()
    orchestrator.run = AsyncMock(side_effect=KeyError("private detail"))
    context = _context(strategy_id)
    decision = await NurseEnforcer(orchestrator=orchestrator).audit(context)
    await router.route(context, decision)
    await _settle()
    return decision


def _alerts(router: OutputRouter) -> list[tuple[str, dict[str, Any]]]:
    nats: Any = router.nats_client
    return [
        (call.args[0], json.loads(call.args[1]))
        for call in nats.publish.await_args_list
        if call.args[0].startswith("alerts.")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy_id", [REALTIME, TA])
async def test_an_accepted_pause_is_told_once(
    target: Target, router: OutputRouter, strategy_id: str
) -> None:
    decision = await _crash(router, strategy_id)

    [(subject, payload)] = _alerts(router)
    assert subject == f"alerts.cio.fail_safe.{strategy_id}"
    assert payload["severity"] == "critical"
    message = payload["message"]
    assert strategy_id in message
    assert ACCEPTED in message
    assert "Check now whether the strategy is on." in message
    assert "stays off until a person switches it on or a later timed pause" in message
    assert "CIO will not switch it on again" not in message
    assert "Cause: KeyError (CIO log, correlation id correlation-7)" in message
    assert "private detail" not in message
    assert "failure_cause" not in decision.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy_id", [REALTIME, TA])
@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(httpx.Response(503), id="status"),
        pytest.param(httpx.Response(200, json={"success": False}), id="refused"),
        pytest.param(httpx.ReadTimeout(""), id="timeout"),
        pytest.param(httpx.ConnectError("refused"), id="connection"),
    ],
)
async def test_a_pause_that_did_not_work_is_told_as_such(
    target: Target, router: OutputRouter, strategy_id: str, answer: Any
) -> None:
    target.answer = answer
    await _crash(router, strategy_id)

    [(_, payload)] = _alerts(router)
    assert NOT_CONFIRMED in payload["message"]
    assert ACCEPTED not in payload["message"]
    assert "Check now whether the strategy is on." in payload["message"]
    assert "stays off" not in payload["message"]


@pytest.mark.asyncio
async def test_a_strategy_without_a_known_service_is_told_too(
    target: Target, router: OutputRouter
) -> None:
    await _crash(router, "nobody_knows_this_one")

    assert target.writes == []
    [(subject, payload)] = _alerts(router)
    assert subject == "alerts.cio.fail_safe.nobody_knows_this_one"
    assert NOT_CONFIRMED in payload["message"]


@pytest.mark.asyncio
async def test_repeats_are_held_back_but_no_strategy_and_no_change_is(
    target: Target, router: OutputRouter
) -> None:
    for _ in range(5):
        await _crash(router, REALTIME)
        await _crash(router, "spread_liquidity")
    subjects = [subject for subject, _ in _alerts(router)]
    assert subjects == [
        f"alerts.cio.fail_safe.{REALTIME}",
        "alerts.cio.fail_safe.spread_liquidity",
    ]

    target.answer = httpx.Response(503)
    await _crash(router, REALTIME)
    assert len(_alerts(router)) == 3

    for key in router._fail_safe_alerts:
        router._fail_safe_alerts[key] -= FAIL_SAFE_ALERT_REPEAT_SECONDS
    await _crash(router, REALTIME)
    assert len(_alerts(router)) == 4


@pytest.mark.asyncio
async def test_a_result_that_changes_back_is_told_again(
    target: Target, router: OutputRouter
) -> None:
    for status in (503, 200, 200, 503, 503):
        target.answer = httpx.Response(status, json={"success": True})
        await _crash(router, REALTIME)

    told = [ACCEPTED in payload["message"] for _, payload in _alerts(router)]
    assert told == [False, True, False]


@pytest.mark.asyncio
async def test_free_text_of_the_model_is_not_the_cause(
    target: Target, router: OutputRouter
) -> None:
    crashed = await _crash(router, TA)
    answered = crashed.model_copy(
        update={"failure_cause": None, "justification": "edge <0 at size 1234.5 USD"}
    )
    await router.route(_context(REALTIME), answered)
    await _settle()

    _, (_, payload) = _alerts(router)
    assert "1234.5" not in payload["message"] and "<" not in payload["message"]
    assert "Cause: not an error, the decision step asked" in payload["message"]


@pytest.mark.asyncio
async def test_a_broken_alert_path_leaves_the_pause_alone_and_is_tried_again(
    target: Target, router: OutputRouter
) -> None:
    async def publish(subject: str, *_: Any, **__: Any) -> None:
        if subject.startswith("alerts."):
            raise RuntimeError("alert path down")

    nats: Any = router.nats_client
    nats.publish.side_effect = publish
    await _crash(router, REALTIME)
    await _crash(router, REALTIME)

    assert len(target.writes) == 2
    assert len(_alerts(router)) == 2


@pytest.mark.asyncio
async def test_route_waits_for_neither_the_pause_nor_the_alert(
    target: Target, router: OutputRouter
) -> None:
    target.hold = asyncio.Event()
    await asyncio.wait_for(_crash(router, REALTIME), timeout=5)
    assert len(target.writes) == 1
    assert _alerts(router) == []

    target.hold.set()
    await _settle()
    assert len(_alerts(router)) == 1


@pytest.mark.asyncio
async def test_a_dry_run_tells_nobody(
    target: Target, router: OutputRouter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DRY_RUN", "true")
    await _crash(router, REALTIME)

    assert target.writes == []
    assert _alerts(router) == []


@pytest.mark.asyncio
async def test_the_realtime_request_is_unchanged(
    target: Target, router: OutputRouter
) -> None:
    await _crash(router, REALTIME)

    assert target.writes == [
        (
            "PUT",
            f"http://realtime/api/v1/strategies/{REALTIME}/state",
            {
                "state": "paused",
                "changed_by": f"petrosa-cio:lifecycle:{REALTIME}",
                "reason": "CRITICAL_FAIL_SAFE: CRITICAL_FAILURE: System error or unhandled exception. "
                "Safe-failing to FAIL_SAFE.",
            },
        )
    ]


@pytest.mark.asyncio
async def test_the_alert_reaches_the_persons_chat(
    target: Target, router: OutputRouter
) -> None:
    await _crash(router, REALTIME)
    [(subject, payload)] = _alerts(router)

    send: Any = AsyncMock(return_value=True)
    consumer = AlertsConsumer(
        AsyncMock(), environment="test", telegram=MagicMock(send=send)
    )
    await consumer._handle_message(
        MagicMock(subject=subject, data=json.dumps(payload).encode())
    )

    text = send.await_args.args[0]
    assert REALTIME in text
    assert "stays off until a person" in text
