"""An emergency pause or parameter change keeps a strategy's stored settings (petrosa-cio#530)."""

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from cio.core.router import OutputRouter
from cio.models import (
    ActionType,
    ActivationRecommendation,
    AppliedParamChange,
    ConfidenceLevel,
    DecisionResult,
    HealthStatus,
    ParamChangeDirection,
    RegimeFit,
    TriggerContext,
)

TA = "momentum_pulse"
OTHER = "doji_reversal"
REALTIME = "iceberg_detector"
LIMITS = {
    "stop_loss_pct": 0.02,
    "take_profit_pct": 0.05,
    "leverage": 3,
    "max_hold_hours": 12,
}


class Services:
    """Data-manager, ta-bot and realtime-strategies behind one client; records every write."""

    def __init__(self) -> None:
        self.enabled: Any = [TA, OTHER, "rsi_extreme_reversal"]
        self.parameters: Any = dict(LIMITS)
        self.read_fault: Any = None
        self.writes: list[tuple[str, str, dict[str, Any]]] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0)
        if request.method != "GET":
            body = json.loads(request.content)
            self.writes.append((request.method, str(request.url), body))
            if "enabled_strategies" in body:
                self.enabled = body["enabled_strategies"]
            return httpx.Response(200, json={"success": True})
        # Only data-manager has the stored values; ta-bot may answer with built-in ones.
        assert request.url.host == "data-manager"
        if isinstance(self.read_fault, Exception):
            raise self.read_fault
        if self.read_fault is not None:
            return self.read_fault
        if request.url.path.endswith("/application"):
            return _ok({"enabled_strategies": self.enabled})
        return _ok({"parameters": self.parameters})


def _ok(data: Any) -> httpx.Response:
    return httpx.Response(200, json={"success": True, "data": data})


READ_FAULTS = [
    pytest.param(httpx.Response(503), id="status"),
    pytest.param(httpx.Response(200, json={"success": False}), id="reported"),
    pytest.param(httpx.Response(200, text="not json"), id="not-json"),
    pytest.param(_ok(None), id="no-data"),
    pytest.param(httpx.ReadTimeout(""), id="timeout"),
    pytest.param(httpx.ConnectError("refused"), id="connection"),
]


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> Services:
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("DATA_MANAGER_URL", "http://data-manager")
    monkeypatch.setenv("CIO_REALTIME_PAUSE_MODE", "apply")
    return Services()


@pytest.fixture
def router(services: Services) -> OutputRouter:
    cache = AsyncMock()
    cache.get = AsyncMock(return_value=None)
    made = OutputRouter(
        nats_client=AsyncMock(),
        vector_client=AsyncMock(),
        ta_bot_url="http://ta-bot",
        realtime_strategies_url="http://realtime",
        cache=cache,
    )
    made.http_client = httpx.AsyncClient(transport=httpx.MockTransport(services))
    return made


def _decision(
    action: ActionType = ActionType.FAIL_SAFE, **extra: Any
) -> DecisionResult:
    return DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=action,
        justification="crash",
        thought_trace="test",
        **extra,
    )


async def _answer(value: Any) -> Any:
    return value


async def _route(
    router: OutputRouter, action: ActionType, strategy_id: str, **extra: Any
) -> None:
    context = MagicMock(spec=TriggerContext)
    context.strategy_id = strategy_id
    context.decision_id = "decision"
    context.correlation_id = "correlation"
    context.trigger_payload = {"symbol": "BTCUSDT"}
    await router.route(context, _decision(action, **extra))
    for _ in range(50):
        await asyncio.sleep(0)


async def _change_stop(router: OutputRouter, strategy_id: str) -> None:
    change = AppliedParamChange(
        strategy_id=strategy_id,
        timestamp=datetime.now(UTC),
        param="stop_loss_pct",
        old_value=0.02,
        new_value=0.03,
        direction=ParamChangeDirection.INCREASE,
        reason="wider",
    )
    await _route(router, ActionType.MODIFY_PARAMS, strategy_id, param_change=change)


def _subjects(router: OutputRouter) -> list[str]:
    nats: Any = router.nats_client
    return [call.args[0] for call in nats.publish.await_args_list]


def _problems(caplog: pytest.LogCaptureFixture, strategy_id: str) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno >= logging.WARNING and strategy_id in record.getMessage()
    ]


@pytest.mark.asyncio
async def test_fail_safe_takes_the_strategy_off_the_list(
    services: Services, router: OutputRouter
) -> None:
    await _route(router, ActionType.FAIL_SAFE, TA)

    assert services.writes == [
        (
            "POST",
            "http://ta-bot/api/v1/config/application",
            {
                "enabled_strategies": [OTHER, "rsi_extreme_reversal"],
                "changed_by": f"petrosa-cio:{TA}",
                "reason": "CRITICAL_FAIL_SAFE: crash",
                "validate_only": False,
            },
        )
    ]
    assert f"cio.failure.{TA}" in _subjects(router)


@pytest.mark.asyncio
async def test_two_fail_safes_at_once_both_hold(
    services: Services, router: OutputRouter
) -> None:
    await asyncio.gather(
        _route(router, ActionType.FAIL_SAFE, TA),
        _route(router, ActionType.FAIL_SAFE, OTHER),
    )

    assert services.enabled == ["rsi_extreme_reversal"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", READ_FAULTS)
async def test_fail_safe_sends_nothing_after_a_failed_read(
    services: Services,
    router: OutputRouter,
    caplog: pytest.LogCaptureFixture,
    fault: Any,
) -> None:
    services.read_fault = fault
    await _route(router, ActionType.FAIL_SAFE, TA)

    assert services.writes == []
    assert any("FAILED_TO_APPLY" in line for line in _problems(caplog, TA))
    assert f"cio.failure.{TA}" in _subjects(router)


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [[TA], [], [OTHER], None])
async def test_fail_safe_never_sends_an_empty_or_unchanged_list(
    services: Services,
    router: OutputRouter,
    caplog: pytest.LogCaptureFixture,
    enabled: Any,
) -> None:
    services.enabled = enabled
    await _route(router, ActionType.FAIL_SAFE, TA)

    assert services.writes == []
    reason = "FAIL_SAFE_ALREADY_OFF" if enabled == [OTHER] else "FAILED_TO_APPLY"
    assert any(reason in line for line in _problems(caplog, TA))
    assert f"cio.failure.{TA}" in _subjects(router)


def _alerts(router: OutputRouter) -> list[str]:
    nats: Any = router.nats_client
    return [
        json.loads(call.args[1])["message"]
        for call in nats.publish.await_args_list
        if call.args[0] == f"alerts.cio.fail_safe.{TA}"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "enabled"),
    [
        pytest.param(httpx.Response(503), None, id="list-unreadable"),
        pytest.param(None, [], id="list-empty"),
        pytest.param(None, [TA], id="last-one"),
    ],
)
async def test_a_pause_that_was_not_sent_is_told_as_not_confirmed(
    services: Services, router: OutputRouter, fault: Any, enabled: Any
) -> None:
    services.read_fault, services.enabled = fault, enabled
    assert (
        await router._send_ta_bot_fail_safe_pause("http://ta-bot/x", "r", TA, "c")
        is False
    )
    await _route(router, ActionType.FAIL_SAFE, TA)

    assert services.writes == []
    [message] = _alerts(router)
    assert "was not confirmed. The strategy may still be trading." in message


@pytest.mark.asyncio
async def test_a_pause_ta_bot_accepted_is_told_as_accepted(
    services: Services, router: OutputRouter
) -> None:
    await _route(router, ActionType.FAIL_SAFE, TA)

    [message] = _alerts(router)
    assert "the service accepted it." in message


TOLD = {
    "accepted": "the service accepted it.",
    "not confirmed": "was not confirmed. The strategy may still be trading.",
    "already off": "is already off ta-bot's list, so nothing was sent.",
}


def _told(router: OutputRouter) -> list[str]:
    """Which result each message names; exactly one each."""
    found = []
    for message in _alerts(router):
        [name] = [name for name, text in TOLD.items() if text in message]
        found.append(name)
    return found


async def _pause(
    services: Services, router: OutputRouter, enabled: Any, fault: Any = None
) -> None:
    services.enabled, services.read_fault = enabled, fault
    await _route(router, ActionType.FAIL_SAFE, TA)


ON, OFF = [TA, OTHER, "rsi_extreme_reversal"], [OTHER, "rsi_extreme_reversal"]
DOWN = httpx.Response(503)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("steps", "told"),
    [
        pytest.param([(ON, None), (OFF, None)], ["accepted"], id="after-accepted"),
        pytest.param(
            [(ON, DOWN), (OFF, None), (OFF, None)],
            ["not confirmed", "already off"],
            id="after-not-confirmed",
        ),
        pytest.param([(OFF, None), (OFF, None)], ["already off"], id="nothing-before"),
        pytest.param(
            [(ON, None), (OFF, None), (ON, DOWN)],
            ["accepted", "not confirmed"],
            id="put-back-then-failed",
        ),
        pytest.param(
            [(ON, DOWN), (OFF, None), (ON, DOWN)],
            ["not confirmed", "already off", "not confirmed"],
            id="failed-again",
        ),
        pytest.param(
            [(ON, None), (ON, DOWN), (OFF, None), (ON, None)],
            ["accepted", "not confirmed", "already off", "accepted"],
            id="every-change",
        ),
    ],
)
async def test_already_off_is_its_own_result(
    services: Services, router: OutputRouter, steps: Any, told: list[str]
) -> None:
    for enabled, fault in steps:
        await _pause(services, router, enabled, fault)

    assert _told(router) == told


@pytest.mark.asyncio
async def test_already_off_is_told_when_the_accepted_message_was_lost(
    services: Services, router: OutputRouter
) -> None:
    nats: Any = router.nats_client
    nats.publish.side_effect = RuntimeError("alert path down")
    await router._alert_fail_safe(
        asyncio.create_task(_answer(True)), TA, _decision(), "d", "c"
    )
    nats.publish.side_effect = None
    nats.publish.reset_mock()
    await _pause(services, router, OFF)

    assert _told(router) == ["already off"]


@pytest.mark.asyncio
async def test_a_slow_accepted_message_does_not_silence_after_a_newer_failure(
    services: Services, router: OutputRouter
) -> None:
    gate = asyncio.Event()

    async def publish(subject: str, body: bytes, **_: Any) -> None:
        if b"accepted" in body and subject.startswith("alerts."):
            await gate.wait()

    nats: Any = router.nats_client
    nats.publish.side_effect = publish
    await _pause(services, router, ON)
    await _pause(services, router, ON, DOWN)
    gate.set()
    await _pause(services, router, OFF)

    assert sorted(_told(router)) == ["accepted", "already off", "not confirmed"]


@pytest.mark.asyncio
async def test_an_unknown_answer_is_told_as_not_confirmed(router: OutputRouter) -> None:
    for answer in (None, "something else", 1):
        router._fail_safe_alerts.clear()
        await router._alert_fail_safe(
            asyncio.create_task(_answer(answer)), TA, _decision(), "d", "c"
        )

    assert _told(router) == ["not confirmed"] * 3


@pytest.mark.asyncio
async def test_parameter_change_keeps_the_other_limits(
    services: Services, router: OutputRouter
) -> None:
    await _change_stop(router, TA)

    [(method, url, body)] = services.writes
    assert (method, url) == ("POST", f"http://ta-bot/api/v1/strategies/{TA}/config")
    assert body["parameters"] == {**LIMITS, "stop_loss_pct": 0.03}


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", [*READ_FAULTS, pytest.param(None, id="empty")])
async def test_parameter_change_sends_nothing_when_settings_are_unknown(
    services: Services,
    router: OutputRouter,
    caplog: pytest.LogCaptureFixture,
    fault: Any,
) -> None:
    services.read_fault = fault
    if fault is None:
        services.parameters = {}
    await _change_stop(router, TA)

    assert services.writes == []
    cache: Any = router.cache
    cache.set.assert_not_awaited()
    assert len(_problems(caplog, TA)) == 1


@pytest.mark.asyncio
async def test_realtime_requests_are_unchanged(
    services: Services, router: OutputRouter, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    await _route(router, ActionType.FAIL_SAFE, REALTIME)
    await _change_stop(router, REALTIME)

    assert services.writes == [
        (
            "PUT",
            f"http://realtime/api/v1/strategies/{REALTIME}/state",
            {
                "state": "paused",
                "changed_by": f"petrosa-cio:lifecycle:{REALTIME}",
                "reason": "CRITICAL_FAIL_SAFE: crash",
            },
        )
    ]
    assert "SHADOW_PARAMS" in caplog.text
