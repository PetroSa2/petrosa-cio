"""The router's two data-manager reads carry CIO's service identity; the strategy services never get it (#547)."""

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from cio.core import internal_headers as headers_module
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
NAME = "cio-made-up"
TOKEN = "made-up-dm-token-547"
APPLICATION = "/api/v1/config/application"
STRATEGY = f"/api/v1/config/strategies/{TA}"


class Services:
    """Data-manager that refuses a caller without a valid identity, plus ta-bot and realtime-strategies."""

    def __init__(self) -> None:
        self.enforce = True
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "data-manager" and self.enforce:
            if (
                request.headers.get("X-Petrosa-Service") != NAME
                or request.headers.get("Authorization") != f"Bearer {TOKEN}"
            ):
                return httpx.Response(401, json={"detail": "refused"})
        if request.method != "GET":
            return httpx.Response(200, json={"success": True})
        if request.url.path == APPLICATION:
            data: dict[str, Any] = {"enabled_strategies": [TA, OTHER]}
        else:
            data = {"parameters": {"stop_loss_pct": 0.02, "leverage": 3}}
        return httpx.Response(200, json={"success": True, "data": data})

    def to(self, host: str) -> list[httpx.Request]:
        return [request for request in self.requests if request.url.host == host]

    def writes(self) -> list[tuple[str, str, dict[str, Any]]]:
        return [
            (request.url.host, request.url.path, json.loads(request.content))
            for request in self.requests
            if request.method != "GET"
        ]


@pytest.fixture
def services(monkeypatch: pytest.MonkeyPatch) -> Services:
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("DATA_MANAGER_URL", "http://data-manager")
    monkeypatch.setenv("CIO_REALTIME_PAUSE_MODE", "apply")
    monkeypatch.setenv("CIO_REALTIME_PARAMS_MODE", "apply")
    monkeypatch.setenv("DM_SERVICE_NAME", NAME)
    monkeypatch.setenv("DM_SERVICE_TOKEN", TOKEN)
    return Services()


def _router(services: Services | None = None) -> OutputRouter:
    cache = AsyncMock()
    cache.get = AsyncMock(return_value=None)
    made = OutputRouter(
        nats_client=AsyncMock(),
        vector_client=AsyncMock(),
        ta_bot_url="http://ta-bot",
        realtime_strategies_url="http://realtime",
        cache=cache,
    )
    if services is not None:
        # Only the transport is replaced: the router's own default headers stay under test.
        made.http_client._transport = httpx.MockTransport(services)
    return made


async def _route(router: OutputRouter, action: ActionType, strategy_id: str) -> None:
    extra: dict[str, Any] = {}
    if action == ActionType.MODIFY_PARAMS:
        extra["param_change"] = AppliedParamChange(
            strategy_id=strategy_id,
            timestamp=datetime.now(UTC),
            param="stop_loss_pct",
            old_value=0.02,
            new_value=0.03,
            direction=ParamChangeDirection.INCREASE,
            reason="wider",
        )
    context = MagicMock(spec=TriggerContext)
    context.strategy_id = strategy_id
    context.decision_id = "decision"
    context.correlation_id = "correlation"
    context.trigger_payload = {"symbol": "BTCUSDT"}
    decision = DecisionResult(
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
    await router.route(context, decision)
    others = asyncio.all_tasks() - {asyncio.current_task()}
    if others:
        await asyncio.wait(others, timeout=5)


READS = [
    pytest.param(ActionType.FAIL_SAFE, APPLICATION, id="emergency-pause"),
    pytest.param(ActionType.MODIFY_PARAMS, STRATEGY, id="parameter-change"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "path"), READS)
async def test_the_read_carries_the_service_identity(
    services: Services, action: ActionType, path: str
) -> None:
    services.enforce = False

    await _route(_router(services), action, TA)

    (read,) = services.to("data-manager")
    assert (read.method, read.url.path) == ("GET", path)
    assert read.headers.get("X-Petrosa-Service") == NAME
    assert read.headers.get("Authorization") == f"Bearer {TOKEN}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token",
    [
        TOKEN,
        pytest.param(f"{TOKEN}\n", id="line-break"),
        pytest.param(f" {TOKEN}\r\n", id="spaces"),
    ],
)
async def test_both_go_through_when_data_manager_refuses_unknown_callers(
    services: Services, monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    monkeypatch.setenv("DM_SERVICE_TOKEN", token)
    router = _router(services)

    await _route(router, ActionType.FAIL_SAFE, TA)
    await _route(router, ActionType.MODIFY_PARAMS, TA)

    (pause_host, pause_path, pause), (host, path, change) = services.writes()
    assert (pause_host, pause_path) == ("ta-bot", APPLICATION)
    assert pause["enabled_strategies"] == [OTHER]
    assert (host, path) == ("ta-bot", f"/api/v1/strategies/{TA}/config")
    assert change["parameters"] == {"stop_loss_pct": 0.03, "leverage": 3}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "strategy_id", "host"),
    [
        (ActionType.FAIL_SAFE, TA, "ta-bot"),
        (ActionType.MODIFY_PARAMS, TA, "ta-bot"),
        # The normal pause reads the application settings from ta-bot itself.
        (ActionType.PAUSE_STRATEGY, TA, "ta-bot"),
        (ActionType.FAIL_SAFE, REALTIME, "realtime"),
        (ActionType.MODIFY_PARAMS, REALTIME, "realtime"),
        (ActionType.PAUSE_STRATEGY, REALTIME, "realtime"),
    ],
)
async def test_strategy_services_never_get_the_token(
    services: Services, action: ActionType, strategy_id: str, host: str
) -> None:
    router = _router(services)

    await _route(router, action, strategy_id)

    sent = services.to(host)
    assert sent
    for request in sent:
        assert "Authorization" not in request.headers
        assert TOKEN not in str(request.headers.raw) + request.content.decode()
    # Auto-resume sends through this client too.
    assert "Authorization" not in router.http_client.headers


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "path"), READS)
@pytest.mark.parametrize("token", [None, "", " \n"])
async def test_without_a_token_only_the_name_is_sent(
    services: Services,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    action: ActionType,
    path: str,
    token: str | None,
) -> None:
    if token is None:
        monkeypatch.delenv("DM_SERVICE_TOKEN")
    else:
        monkeypatch.setenv("DM_SERVICE_TOKEN", token)
    monkeypatch.setattr(headers_module, "_warned_missing_dm_token", False)
    services.enforce = False

    await _route(_router(services), action, TA)

    (read,) = services.to("data-manager")
    assert read.headers.get("X-Petrosa-Service") == NAME
    assert "Authorization" not in read.headers
    assert [host for host, _, _ in services.writes()] == ["ta-bot"]
    assert caplog.text.count("DM_SERVICE_TOKEN is not set") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("action", [ActionType.FAIL_SAFE, ActionType.MODIFY_PARAMS])
async def test_a_refused_identity_sends_nothing(
    services: Services,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    action: ActionType,
) -> None:
    monkeypatch.setenv("DM_SERVICE_TOKEN", "made-up-wrong-547")

    await _route(_router(services), action, TA)

    assert services.writes() == []
    assert "status=401" in caplog.text
    assert "made-up-wrong-547" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["", "\n"])
@pytest.mark.parametrize("action", [ActionType.FAIL_SAFE, ActionType.MODIFY_PARAMS])
async def test_no_log_line_holds_the_token(
    services: Services,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    action: ActionType,
    ending: str,
) -> None:
    """Over a real connection: the real HTTP client quotes a header it refuses."""
    received: list[bytes] = []

    async def answer(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        received.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(
            b"HTTP/1.1 401 Unauthorized\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setenv("DATA_MANAGER_URL", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("DM_SERVICE_TOKEN", TOKEN + ending)
    caplog.set_level(logging.DEBUG)
    router = _router()
    try:
        # Not _route: the server's own tasks are in the loop too.
        if action == ActionType.FAIL_SAFE:
            await router._send_ta_bot_fail_safe_pause(
                f"http://ta-bot{APPLICATION}", "crash", TA, "correlation"
            )
        else:
            await _route(router, action, TA)
    finally:
        await router.close()
        server.close()

    assert f"Authorization: Bearer {TOKEN}\r\n".encode() in received[0]
    assert "status=401" in caplog.text
    assert TOKEN not in caplog.text
