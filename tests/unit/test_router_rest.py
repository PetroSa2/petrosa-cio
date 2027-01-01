import asyncio
import logging
import os
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cio.core.auto_resume import PauseEntry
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
from cio.models.enums import RejectionSource


@pytest.fixture(autouse=True)
def mock_ta_bot_application_config_get():
    response = MagicMock(status_code=200)
    response.json.return_value = {
        "success": True,
        "data": {
            "enabled_strategies": [
                "momentum_pulse",
                "rsi_extreme_reversal",
                "doji_reversal",
                "shooting_star_reversal",
            ],
            "parameters": {"stop_loss_pct": 0.02},
        },
    }
    with patch("httpx.AsyncClient.get", new_callable=AsyncMock) as mock_get:
        mock_get.return_value = response
        yield mock_get


@pytest.mark.asyncio
async def test_output_router_rest_modify_params_active():
    """Verifies REST POST is called for MODIFY_PARAMS when DRY_RUN is false."""
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    mock_cache = AsyncMock()

    # Initialize with explicit URLs
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        realtime_strategies_url="http://realtime",
        cache=mock_cache,
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "momentum_pulse"  # TA_BOT
    context.decision_id = "test-decision-id"
    context.correlation_id = "rest-active-id"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.MODIFY_PARAMS,
        justification="Test",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client, "post", new_callable=AsyncMock
        ) as mock_post:
            mock_post.return_value.status_code = 200
            await router.route(context, decision)

            mock_post.assert_called_once()
            args, kwargs = mock_post.call_args
            assert "http://ta-bot/api/v1/strategies/momentum_pulse/config" in args[0]
            assert kwargs["json"]["changed_by"] == "petrosa-cio:momentum_pulse"

            # Verify freeze key set
            mock_cache.set.assert_called_with(
                "cio:freeze:momentum_pulse", "LOCKED", ttl=1800
            )


@pytest.mark.asyncio
async def test_output_router_rest_429_handling():
    """Verifies Redis freeze is set with retry_after on 429 response."""
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)  # not frozen → POST proceeds
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        cache=mock_cache,
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "rsi_extreme_reversal"  # registered TA_BOT strategy
    context.decision_id = "test-decision-id"
    context.correlation_id = "rest-429-id"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.MODIFY_PARAMS,
        justification="Test",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client, "post", new_callable=AsyncMock
        ) as mock_post:
            mock_response = MagicMock()
            mock_response.status_code = 429
            mock_response.json.return_value = {"retry_after": 7200}
            mock_response.text = "Rate limit exceeded"
            mock_post.return_value = mock_response

            await router.route(context, decision)

            # Verify freeze key set with TTL from response
            mock_cache.set.assert_called_with(
                "cio:freeze:rsi_extreme_reversal", "LOCKED", ttl=7200
            )


@pytest.mark.asyncio
async def test_output_router_rest_pause_strategy_freeze():
    """Verifies Redis freeze is set on successful PAUSE_STRATEGY."""
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)  # not frozen → POST proceeds
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        cache=mock_cache,
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "doji_reversal"  # registered TA_BOT strategy
    context.decision_id = "test-decision-id"
    context.correlation_id = "rest-pause-id"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.PAUSE_STRATEGY,
        justification="Test",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client, "post", new_callable=AsyncMock
        ) as mock_post:
            mock_post.return_value.status_code = 200
            await router.route(context, decision)

            # Verify freeze key set with 1800s TTL (AC3)
            mock_cache.set.assert_called_with(
                "cio:freeze:doji_reversal", "LOCKED", ttl=1800
            )
            # Verify changed_by format (AC1)
            assert (
                mock_post.call_args[1]["json"]["changed_by"]
                == "petrosa-cio:doji_reversal"
            )


@pytest.mark.asyncio
async def test_output_router_rest_pause_skips_when_application_config_is_rejected(
    mock_ta_bot_application_config_get,
):
    response = MagicMock(status_code=503, text="temporarily unavailable")
    response.json.return_value = {
        "success": False,
        "error": {"code": "UNAVAILABLE", "message": "try later"},
    }
    mock_ta_bot_application_config_get.return_value = response
    router = OutputRouter(
        nats_client=AsyncMock(),
        vector_client=AsyncMock(),
        ta_bot_url="http://ta-bot",
        cache=AsyncMock(),
    )
    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "fox_trap_reversal"
    context.decision_id = "application-config-error"
    context.correlation_id = "application-config-error"
    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.PAUSE_STRATEGY,
        justification="Test",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client, "post", new_callable=AsyncMock
        ) as mock_post:
            await router.route(context, decision)

    mock_post.assert_not_called()


@pytest.mark.asyncio
async def test_output_router_rest_429_fallback_ttl():
    """Verifies Redis freeze uses default 3600s if json parsing fails on 429."""
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)  # not frozen → POST proceeds
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        cache=mock_cache,
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "rsi_extreme_reversal"  # registered TA_BOT strategy
    context.decision_id = "test-decision-id"
    context.correlation_id = "rest-429-fallback"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.MODIFY_PARAMS,
        justification="Test",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client, "post", new_callable=AsyncMock
        ) as mock_post:
            mock_response = MagicMock()
            mock_response.status_code = 429
            mock_response.json.side_effect = Exception("Invalid JSON")
            mock_response.text = "Too many requests"
            mock_post.return_value = mock_response

            await router.route(context, decision)

            # Verify freeze key set with fallback TTL (3600)
            mock_cache.set.assert_called_with(
                "cio:freeze:rsi_extreme_reversal", "LOCKED", ttl=3600
            )


@pytest.mark.asyncio
async def test_output_router_rest_cache_unavailable_warning(caplog):
    """Verifies warning is logged if cache is unavailable during success."""
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        cache=None,  # No cache
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "hammer_reversal_pattern"  # registered TA_BOT strategy
    context.decision_id = "test-decision-id"
    context.correlation_id = "no-cache-id"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.MODIFY_PARAMS,
        justification="Test",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client, "post", new_callable=AsyncMock
        ) as mock_post:
            mock_post.return_value.status_code = 200
            await router.route(context, decision)

            assert "FREEZE_SKIPPED: cache unavailable" in caplog.text


@pytest.mark.asyncio
async def test_output_router_rest_fail_safe_identity():
    """Verifies FAIL_SAFE action uses per-strategy changed_by."""
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "shooting_star_reversal"  # registered TA_BOT strategy
    context.decision_id = "test-decision-id"
    context.correlation_id = "fail-safe-id"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.FAIL_SAFE,
        justification="Critical failure",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client, "post", new_callable=AsyncMock
        ) as mock_post:
            await router.route(context, decision)

            # Wait a tiny bit for background task
            await asyncio.sleep(0.01)

            mock_post.assert_called_once()
            _, kwargs = mock_post.call_args
            assert kwargs["json"]["changed_by"] == "petrosa-cio:shooting_star_reversal"


@pytest.mark.asyncio
async def test_realtime_pause_uses_lifecycle_state_even_when_tuning_frozen():
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value="LOCKED")
    with patch.dict(os.environ, {"CIO_REALTIME_PAUSE_MODE": "apply"}):
        router = OutputRouter(
            nats_client=mock_nc,
            vector_client=mock_vc,
            ta_bot_url="http://ta-bot",
            realtime_strategies_url="http://realtime",
            cache=mock_cache,
        )
    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "iceberg_detector"
    context.decision_id = "decision"
    context.correlation_id = "correlation"
    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.PAUSE_STRATEGY,
        justification="pause it",
        thought_trace="test",
    )
    response = MagicMock(status_code=200, text="")
    response.json.return_value = {"success": True}
    pause_started_at = datetime.now(UTC).timestamp()
    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(router.http_client, "put", new_callable=AsyncMock) as put:
            put.return_value = response
            await router.route(context, decision)

    put.assert_awaited_once()
    assert put.await_args.args[0] == (
        "http://realtime/api/v1/strategies/iceberg_detector/state"
    )
    payload = put.await_args.kwargs["json"]
    assert payload["state"] == "paused"
    assert payload["reason"] == "CIO_PAUSE: pause it"
    assert payload["changed_by"] == "petrosa-cio:lifecycle:iceberg_detector"
    assert payload["expires_at"] >= pause_started_at + 1799
    mock_cache.set.assert_not_called()


@pytest.mark.asyncio
async def test_realtime_pause_defaults_to_shadow(caplog):
    caplog.set_level(logging.INFO)
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    mock_cache = AsyncMock()
    pause_registry = AsyncMock()
    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "iceberg_detector"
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
        action=ActionType.PAUSE_STRATEGY,
        justification="pause it",
        thought_trace="test",
    )

    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("CIO_REALTIME_PAUSE_MODE", None)
        router = OutputRouter(
            nats_client=mock_nc,
            vector_client=mock_vc,
            ta_bot_url="http://ta-bot",
            realtime_strategies_url="http://realtime",
            cache=mock_cache,
            pause_registry=pause_registry,
        )
    with patch.object(router.http_client, "put", new_callable=AsyncMock) as put:
        await router.route(context, decision)

    put.assert_not_awaited()
    pause_registry.touch_unavailable.assert_not_awaited()
    pause_registry.remove.assert_not_awaited()
    mock_cache.set.assert_not_called()
    assert [record.message for record in caplog.records].count(
        "SHADOW_PAUSE would pause realtime strategy"
    ) == 1
    record = next(
        record
        for record in caplog.records
        if record.message == "SHADOW_PAUSE would pause realtime strategy"
    )
    assert record.strategy_id == "iceberg_detector"
    assert record.symbol == "BTCUSDT"
    assert record.justification == "pause it"
    assert record.decision_id == "decision"
    assert record.correlation_id == "correlation"


@pytest.mark.asyncio
async def test_realtime_fail_safe_uses_lifecycle_state_and_publishes_failure():
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        realtime_strategies_url="http://realtime",
    )
    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "iceberg_detector"
    context.decision_id = "decision"
    context.correlation_id = "correlation"
    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.FAIL_SAFE,
        justification="critical",
        thought_trace="test",
    )
    response = MagicMock(status_code=200, text="")
    response.json.return_value = {"success": True}
    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(router.http_client, "put", new_callable=AsyncMock) as put:
            put.return_value = response
            await router.route(context, decision)
            await asyncio.sleep(0.01)

    put.assert_awaited_once_with(
        "http://realtime/api/v1/strategies/iceberg_detector/state",
        json={
            "state": "paused",
            "reason": "CRITICAL_FAIL_SAFE: critical",
            "changed_by": "petrosa-cio:lifecycle:iceberg_detector",
        },
    )
    assert any(
        call.args[0] == "cio.failure.iceberg_detector"
        for call in mock_nc.publish.call_args_list
    )


@pytest.mark.asyncio
async def test_output_router_rest_429_clamping():
    """Verifies Redis freeze TTL is clamped between 1s and 86400s."""
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    mock_cache = AsyncMock()
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        cache=mock_cache,
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "volume_surge_breakout"  # registered TA_BOT strategy
    context.decision_id = "test-decision-id"
    context.correlation_id = "rest-429-clamp"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.MODIFY_PARAMS,
        justification="Test",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client, "post", new_callable=AsyncMock
        ) as mock_post:
            # 1. Test too low (0 -> 1)
            mock_response = MagicMock()
            mock_response.status_code = 429
            mock_response.json.return_value = {"retry_after": 0}
            mock_post.return_value = mock_response
            await router.route(context, decision)
            mock_cache.set.assert_called_with(
                "cio:freeze:volume_surge_breakout", "LOCKED", ttl=1
            )

            # 2. Test too high (100000 -> 86400)
            mock_response.json.return_value = {"retry_after": 100000}
            await router.route(context, decision)
            mock_cache.set.assert_called_with(
                "cio:freeze:volume_surge_breakout", "LOCKED", ttl=86400
            )

            # 3. Test float/string coercion
            mock_response.json.return_value = {"retry_after": "120.5"}
            await router.route(context, decision)
            mock_cache.set.assert_called_with(
                "cio:freeze:volume_surge_breakout", "LOCKED", ttl=120
            )


@pytest.mark.asyncio
async def test_output_router_rest_dry_run():
    """Verifies REST POST is NOT called when DRY_RUN is true."""
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        realtime_strategies_url="http://realtime",
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "orderbook_skew"  # REALTIME
    context.decision_id = "test-decision-id"
    context.correlation_id = "rest-dryrun-id"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.PAUSE_STRATEGY,
        justification="Test",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "true"}):
        with patch.object(
            router.http_client, "post", new_callable=AsyncMock
        ) as mock_post:
            await router.route(context, decision)
            mock_post.assert_not_called()


@pytest.mark.asyncio
async def test_output_router_rest_pause_strategy_skips_post_when_frozen():
    """AC4 (cio#169): When strategy is already frozen, no HTTP POST is sent.

    Prevents 429 storms caused by the LLM repeatedly deciding pause_strategy
    for the same strategy within the freeze window.
    """
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    mock_cache = AsyncMock()
    # freeze is set — cache.get returns the LOCKED sentinel
    mock_cache.get = AsyncMock(return_value="LOCKED")

    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        cache=mock_cache,
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "ema_pullback_continuation"  # registered TA_BOT strategy
    context.decision_id = "dedup-test-id"
    context.correlation_id = "dedup-cid"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.PAUSE_STRATEGY,
        justification="Test",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client, "post", new_callable=AsyncMock
        ) as mock_post:
            await router.route(context, decision)
            mock_post.assert_not_called()


@pytest.mark.asyncio
async def test_llm_unavailable_pause_skips_post_when_frozen():
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value="LOCKED")
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        cache=mock_cache,
    )
    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "ema_pullback_continuation"
    context.decision_id = "llm-dedup-test-id"
    context.correlation_id = "llm-dedup-cid"
    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=False,
        cost_viable=False,
        regime_confidence=ConfidenceLevel.LOW,
        regime_fit=RegimeFit.POOR,
        strategy_health=HealthStatus.FAILING,
        activation_recommendation=ActivationRecommendation.PAUSE,
        action=ActionType.PAUSE_STRATEGY,
        justification="LLM_UNAVAILABLE: x",
        thought_trace="LLM_UNAVAILABLE",
        rejection_source=RejectionSource.LLM_UNAVAILABLE,
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client, "post", new_callable=AsyncMock
        ) as mock_post:
            await router.route(context, decision)
            mock_post.assert_not_called()


@pytest.mark.asyncio
async def test_llm_unavailable_pause_posts_and_sets_freeze():
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        cache=mock_cache,
    )
    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "doji_reversal"
    context.decision_id = "llm-post-test-id"
    context.correlation_id = "llm-post-cid"
    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=False,
        cost_viable=False,
        regime_confidence=ConfidenceLevel.LOW,
        regime_fit=RegimeFit.POOR,
        strategy_health=HealthStatus.FAILING,
        activation_recommendation=ActivationRecommendation.PAUSE,
        action=ActionType.PAUSE_STRATEGY,
        justification="LLM_UNAVAILABLE: x",
        thought_trace="LLM_UNAVAILABLE",
        rejection_source=RejectionSource.LLM_UNAVAILABLE,
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client, "post", new_callable=AsyncMock
        ) as mock_post:
            mock_post.return_value.status_code = 200
            await router.route(context, decision)
            mock_post.assert_called_once()
            assert mock_post.call_args.kwargs["json"]["reason"] == (
                "CIO_PAUSE: LLM_UNAVAILABLE: x"
            )
            mock_cache.set.assert_awaited_with(
                "cio:freeze:doji_reversal", "LOCKED", ttl=1800
            )


@pytest.mark.asyncio
async def test_output_router_rest_modify_params_dry_run_shadow_log(caplog):
    """DRY_RUN branch of MODIFY_PARAMS logs [SHADOW MODE] and never POSTs."""
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        realtime_strategies_url="http://realtime",
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "momentum_pulse"
    context.decision_id = "test-decision-id"
    context.correlation_id = "modify-dry-run-id"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.MODIFY_PARAMS,
        justification="Test",
        thought_trace="Test",
    )

    with caplog.at_level("INFO"):
        with patch.dict(os.environ, {"DRY_RUN": "true"}):
            with patch.object(
                router.http_client, "post", new_callable=AsyncMock
            ) as mock_post:
                await router.route(context, decision)
                mock_post.assert_not_called()

    assert "[SHADOW MODE] Would have applied parameter change via REST" in caplog.text


@pytest.mark.asyncio
async def test_output_router_rest_modify_params_builds_params_dict_from_param_change():
    """When decision.param_change is set, the REST payload's `parameters`
    dict is built from it (covers the populated-params_dict branch)."""
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        cache=mock_cache,
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "momentum_pulse"
    context.decision_id = "test-decision-id"
    context.correlation_id = "modify-param-change-id"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.MODIFY_PARAMS,
        justification="Test",
        thought_trace="Test",
        param_change=AppliedParamChange(
            strategy_id="momentum_pulse",
            timestamp=datetime.now(UTC),
            param="threshold",
            old_value=1.0,
            new_value=2.5,
            direction=ParamChangeDirection.INCREASE,
            reason="Test rationale",
        ),
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client, "post", new_callable=AsyncMock
        ) as mock_post:
            mock_post.return_value.status_code = 200
            await router.route(context, decision)

            mock_post.assert_called_once()
            _, kwargs = mock_post.call_args
            assert kwargs["json"]["parameters"] == {
                "stop_loss_pct": 0.02,
                "threshold": 2.5,
            }


@pytest.mark.asyncio
async def test_output_router_rest_modify_params_post_exception_logged(caplog):
    """An exception raised by http_client.post during MODIFY_PARAMS is caught
    and logged, not propagated."""
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        cache=mock_cache,
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "momentum_pulse"
    context.decision_id = "test-decision-id"
    context.correlation_id = "modify-exception-id"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.MODIFY_PARAMS,
        justification="Test",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client,
            "post",
            new_callable=AsyncMock,
            side_effect=Exception("connection reset"),
        ):
            await router.route(context, decision)  # must not raise

    assert "Error applying parameter change via REST" in caplog.text


@pytest.mark.asyncio
async def test_output_router_rest_pause_strategy_429_handling():
    """PAUSE_STRATEGY: a 429 response triggers the rate-limit freeze path
    (mirrors the MODIFY_PARAMS 429 test, but for the PAUSE_STRATEGY branch)."""
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        cache=mock_cache,
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "doji_reversal"
    context.decision_id = "test-decision-id"
    context.correlation_id = "pause-429-id"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.PAUSE_STRATEGY,
        justification="Test",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client, "post", new_callable=AsyncMock
        ) as mock_post:
            mock_response = MagicMock()
            mock_response.status_code = 429
            mock_response.json.return_value = {"retry_after": 900}
            mock_response.text = "Rate limit exceeded"
            mock_post.return_value = mock_response

            await router.route(context, decision)

            mock_cache.set.assert_called_with(
                "cio:freeze:doji_reversal", "LOCKED", ttl=900
            )


@pytest.mark.asyncio
async def test_output_router_rest_pause_strategy_post_exception_logged(caplog):
    """An exception raised by http_client.post during PAUSE_STRATEGY is
    caught and logged, not propagated."""
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        cache=mock_cache,
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "doji_reversal"
    context.decision_id = "test-decision-id"
    context.correlation_id = "pause-exception-id"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.PAUSE_STRATEGY,
        justification="Test",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client,
            "post",
            new_callable=AsyncMock,
            side_effect=Exception("connection reset"),
        ):
            await router.route(context, decision)  # must not raise

    assert "Error applying strategy pause via REST" in caplog.text


@pytest.mark.asyncio
async def test_output_router_rest_pause_strategy_empty_str_exception_logs_exc_type(
    caplog,
):
    """#209 (AC4): several exceptions (e.g. some httpx/connection-reset
    errors) stringify to '' — logging bare str(e) previously produced the
    misleading empty-tail "Error applying strategy pause via REST: " line
    with zero on-call signal. exc_type + a non-empty detail must always be
    present, mirroring the pattern already applied to context_builder.py's
    _fetch_strategy_stats / _fetch_regime (#197)."""
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        cache=mock_cache,
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "doji_reversal"
    context.decision_id = "test-decision-id"
    context.correlation_id = "pause-empty-str-id"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.PAUSE_STRATEGY,
        justification="Test",
        thought_trace="Test",
    )

    class _EmptyStrConnectionResetError(Exception):
        def __str__(self):
            return ""

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client,
            "post",
            new_callable=AsyncMock,
            side_effect=_EmptyStrConnectionResetError(),
        ):
            await router.route(context, decision)  # must not raise

    assert "Error applying strategy pause via REST" in caplog.text
    assert "exc_type=_EmptyStrConnectionResetError" in caplog.text
    assert "detail=<empty>" in caplog.text


@pytest.mark.asyncio
async def test_output_router_rest_modify_params_body_failure_skips_freeze(caplog):
    """petrosa-cio#214 (defect 4, AC): a 200 response whose body reports
    ``{"success": false}`` (the shape ta_bot/realtime-strategies actually
    return on validation failure) must be treated as FAILED_TO_APPLY, not
    SUCCESS — and must NOT set the ``cio:freeze:`` lock, leaving CIO free
    to retry."""
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        cache=mock_cache,
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "momentum_pulse"
    context.decision_id = "test-decision-id"
    context.correlation_id = "body-failure-id"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.MODIFY_PARAMS,
        justification="Test",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client, "post", new_callable=AsyncMock
        ) as mock_post:
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {
                "success": False,
                "error": {"code": "INTERNAL_ERROR", "message": "bad param"},
            }
            mock_response.text = '{"success": false}'
            mock_post.return_value = mock_response

            await router.route(context, decision)

            assert "FAILED_TO_APPLY parameter change" in caplog.text
            mock_cache.set.assert_not_called()


@pytest.mark.asyncio
async def test_output_router_rest_pause_strategy_body_failure_skips_freeze(caplog):
    """petrosa-cio#214: same body-vs-status fix applied to PAUSE_STRATEGY."""
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        cache=mock_cache,
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "doji_reversal"
    context.decision_id = "test-decision-id"
    context.correlation_id = "pause-body-failure-id"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.PAUSE_STRATEGY,
        justification="Test",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client, "post", new_callable=AsyncMock
        ) as mock_post:
            mock_response = MagicMock()
            mock_response.status_code = 503
            mock_response.json.return_value = {
                "success": False,
                "error": {"code": "INTERNAL_ERROR", "message": "bad param"},
            }
            mock_response.text = '{"success": false}'
            mock_post.return_value = mock_response

            await router.route(context, decision)

            assert "FAILED_TO_APPLY strategy pause" in caplog.text
            mock_cache.set.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,strategy_id",
    [
        (ActionType.MODIFY_PARAMS, "momentum_pulse"),
        (ActionType.PAUSE_STRATEGY, "doji_reversal"),
    ],
)
async def test_output_router_rest_validation_error_freezes_and_logs(
    action, strategy_id, caplog
):
    """Deterministic validation failures are bounded and visibly not pauses."""
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)
    router = OutputRouter(
        nats_client=AsyncMock(),
        vector_client=AsyncMock(),
        ta_bot_url="http://ta-bot",
        cache=mock_cache,
    )
    context = MagicMock(spec=TriggerContext)
    context.strategy_id = strategy_id
    context.decision_id = "validation-error-id"
    context.correlation_id = "validation-error-correlation"
    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=action,
        justification="Test",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(router.http_client, "post", new_callable=AsyncMock) as post:
            response = MagicMock(
                status_code=200,
                text='{"success": false}',
            )
            response.json.return_value = {
                "success": False,
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "Unknown parameter: enabled",
                },
            }
            post.return_value = response

            await router.route(context, decision)

    mock_cache.set.assert_awaited_once_with(
        f"cio:freeze:{strategy_id}", "LOCKED", ttl=300
    )
    assert caplog.text.count("FAILED_TO_APPLY") == 1
    assert "did NOT take effect" in caplog.text
    assert "enabled" in caplog.text


@pytest.mark.asyncio
async def test_output_router_rest_fail_safe_validation_error_freezes():
    """FAIL_SAFE inspects its background response without blocking route()."""
    mock_cache = AsyncMock()
    router = OutputRouter(
        nats_client=AsyncMock(),
        vector_client=AsyncMock(),
        ta_bot_url="http://ta-bot",
        cache=mock_cache,
    )
    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "shooting_star_reversal"
    context.decision_id = "fail-safe-validation-id"
    context.correlation_id = "fail-safe-validation-correlation"
    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.FAIL_SAFE,
        justification="Critical failure",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(router.http_client, "post", new_callable=AsyncMock) as post:
            response = MagicMock(status_code=200, text='{"success": false}')
            response.json.return_value = {
                "success": False,
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "Unknown parameter: enabled",
                },
            }
            post.return_value = response
            await router.route(context, decision)
            await asyncio.sleep(0)

    mock_cache.set.assert_awaited_once_with(
        "cio:freeze:shooting_star_reversal", "LOCKED", ttl=300
    )


@pytest.mark.asyncio
async def test_output_router_rest_modify_params_200_no_success_key_still_freezes():
    """Regression: a 2xx body with no ``"success"`` key at all (legacy
    producer response shape) must still be treated as SUCCESS — the new
    body check is additive, never more silent than the prior behavior."""
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    mock_cache = AsyncMock()
    mock_cache.get = AsyncMock(return_value=None)
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
        cache=mock_cache,
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "momentum_pulse"
    context.decision_id = "test-decision-id"
    context.correlation_id = "legacy-body-id"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.MODIFY_PARAMS,
        justification="Test",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch.object(
            router.http_client, "post", new_callable=AsyncMock
        ) as mock_post:
            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {"ok": True}
            mock_post.return_value = mock_response

            await router.route(context, decision)

            mock_cache.set.assert_called_with(
                "cio:freeze:momentum_pulse", "LOCKED", ttl=1800
            )


@pytest.mark.asyncio
async def test_output_router_rest_fail_safe_create_task_exception_logged(caplog):
    """FAIL_SAFE: if scheduling the background REST pause task itself raises,
    the exception is caught and logged, not propagated."""
    mock_nc = AsyncMock()
    mock_vc = AsyncMock()
    router = OutputRouter(
        nats_client=mock_nc,
        vector_client=mock_vc,
        ta_bot_url="http://ta-bot",
    )

    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "shooting_star_reversal"
    context.decision_id = "test-decision-id"
    context.correlation_id = "fail-safe-exception-id"

    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.FAIL_SAFE,
        justification="Critical failure",
        thought_trace="Test",
    )

    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        with patch(
            "cio.core.router.asyncio.create_task",
            side_effect=Exception("no running loop"),
        ):
            await router.route(context, decision)  # must not raise

    assert "Failed to fire fail-safe REST pause" in caplog.text


def _pause_decision(justification="pause it"):
    return DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.PAUSE_STRATEGY,
        justification=justification,
        thought_trace="test",
    )


def _pause_context(strategy_id):
    context = MagicMock(spec=TriggerContext)
    context.strategy_id = strategy_id
    context.decision_id = "decision"
    context.correlation_id = "correlation"
    context.trigger_payload = {"symbol": "BTCUSDT"}
    return context


def _pause_router(mode, *, pause_registry=None, cache=None):
    env = {} if mode is None else {"CIO_REALTIME_PAUSE_MODE": mode}
    with patch.dict(os.environ, env, clear=False):
        if mode is None:
            os.environ.pop("CIO_REALTIME_PAUSE_MODE", None)
        return OutputRouter(
            nats_client=AsyncMock(),
            vector_client=AsyncMock(),
            ta_bot_url="http://ta-bot",
            realtime_strategies_url="http://realtime",
            cache=cache or AsyncMock(),
            pause_registry=pause_registry,
        )


@pytest.mark.parametrize("raw", ["bogus", "", "  APPLYY "])
def test_an_invalid_realtime_pause_mode_falls_back_to_shadow_with_a_warning(
    raw, caplog
):
    caplog.set_level(logging.WARNING)
    router = _pause_router(raw)
    assert router.realtime_pause_mode == "shadow"
    assert (
        "CIO_REALTIME_PAUSE_MODE" in caplog.text
        and "invalid; using shadow" in caplog.text
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, "shadow"),
        ("shadow", "shadow"),
        (" SHADOW ", "shadow"),
        ("apply", "apply"),
        (" Apply", "apply"),
    ],
)
def test_the_realtime_pause_mode_is_read_from_the_environment(raw, expected, caplog):
    caplog.set_level(logging.WARNING)
    assert _pause_router(raw).realtime_pause_mode == expected
    assert "invalid; using shadow" not in caplog.text


@pytest.mark.asyncio
async def test_apply_mode_keeps_todays_realtime_pause_put_and_registry():
    registry = AsyncMock()
    router = _pause_router("apply", pause_registry=registry)
    with patch.object(
        router.http_client,
        "put",
        new_callable=AsyncMock,
        return_value=_ok_put_response(),
    ) as put:
        await router.route(_pause_context("iceberg_detector"), _pause_decision())
    put.assert_awaited_once()
    assert put.await_args.args[0] == (
        "http://realtime/api/v1/strategies/iceberg_detector/state"
    )
    assert put.await_args.kwargs["json"]["state"] == "paused"
    registry.remove.assert_awaited_once()


@pytest.mark.asyncio
async def test_successful_pause_registers_expiry_evidence_and_lifecycle_event():
    registry = AsyncMock()
    registry.record_pause.return_value = PauseEntry(
        "iceberg_detector",
        "realtime-strategies",
        "paused",
        1000,
        1000,
        1800,
        expires_at=2800,
        next_recheck_at=2800,
        pause_reason="pause it",
        guarded_evidence={"ingest": {"verdict": "unhealthy"}},
    )
    evaluator = MagicMock()
    evaluator.pause_evidence.return_value = {"ingest": {"verdict": "unhealthy"}}
    router = _pause_router("apply", pause_registry=registry)
    router.evaluator_subscriber = evaluator

    put_response = MagicMock(status_code=200, text="")
    put_response.json.return_value = {"success": True}
    with patch.object(
        router.http_client,
        "put",
        new_callable=AsyncMock,
        return_value=put_response,
    ) as put:
        await router.route(_pause_context("iceberg_detector"), _pause_decision())

    registry.record_pause.assert_awaited_once()
    assert registry.record_pause.await_args.kwargs["guarded_evidence"] == {
        "ingest": {"verdict": "unhealthy"}
    }
    assert registry.record_pause.await_args.kwargs["reason"] == "ingest: unhealthy"
    payload = put.await_args.kwargs["json"]
    assert payload["expires_at"] > 0
    subjects = [call.args[0] for call in router.nats_client.publish.await_args_list]
    assert "cio.lifecycle.pause.paused.iceberg_detector" in subjects


@pytest.mark.asyncio
async def test_shadow_mode_without_a_registry_still_makes_no_call(caplog):
    caplog.set_level(logging.INFO)
    router = _pause_router("shadow", pause_registry=None)
    with patch.object(router.http_client, "put", new_callable=AsyncMock) as put:
        await router.route(_pause_context("iceberg_detector"), _pause_decision())
    put.assert_not_awaited()
    assert "SHADOW_PAUSE would pause realtime strategy" in caplog.text


@pytest.mark.asyncio
async def test_shadow_mode_in_dry_run_logs_and_makes_no_call(caplog):
    caplog.set_level(logging.INFO)
    registry = AsyncMock()
    router = _pause_router("shadow", pause_registry=registry)
    with (
        patch.dict(os.environ, {"DRY_RUN": "true"}),
        patch.object(router.http_client, "put", new_callable=AsyncMock) as put,
    ):
        await router.route(_pause_context("iceberg_detector"), _pause_decision())
    put.assert_not_awaited()
    registry.remove.assert_not_awaited()
    registry.touch_unavailable.assert_not_awaited()
    assert "SHADOW_PAUSE would pause realtime strategy" in caplog.text


@pytest.mark.asyncio
async def test_ta_bot_pauses_are_unaffected_by_the_realtime_shadow_default(caplog):
    caplog.set_level(logging.INFO)
    registry = AsyncMock()
    cache = AsyncMock()
    cache.get = AsyncMock(return_value=None)  # not frozen: the pause is applied
    router = _pause_router(
        None, pause_registry=registry, cache=cache
    )  # the shadow default
    config_get = MagicMock(status_code=200)
    config_get.json.return_value = {"data": {"strategies": {}}}
    with (
        patch.object(
            router.http_client, "get", new_callable=AsyncMock, return_value=config_get
        ),
        patch.object(
            router.http_client,
            "post",
            new_callable=AsyncMock,
            return_value=_ok_put_response(),
        ) as post,
    ):
        await router.route(_pause_context("shooting_star_reversal"), _pause_decision())
    assert "SHADOW_PAUSE" not in caplog.text
    registry.remove.assert_awaited_once()  # the pause registry is used for a TA-bot strategy
    post.assert_awaited_once()  # a TA-bot pause is a config POST, as before
    assert post.await_args.args[0] == "http://ta-bot/api/v1/config/application"


def _config_answer(status_code, body):
    answer = MagicMock(status_code=status_code, text="")
    answer.json.return_value = body
    return answer


_CONFIG_UNAVAILABLE = {"success": False, "error": {"code": "CONFIG_UNAVAILABLE"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("frozen", [None, "LOCKED"])
@pytest.mark.parametrize(
    "config_read",
    [
        pytest.param(
            {"return_value": _config_answer(200, _CONFIG_UNAVAILABLE)},
            id="config-unavailable",
        ),
        pytest.param({"return_value": _config_answer(503, {})}, id="status-503"),
        pytest.param({"side_effect": TimeoutError()}, id="raises"),
    ],
)
async def test_a_pause_keeps_its_audit_record_when_the_config_read_fails(
    config_read, frozen, caplog
):
    registry = AsyncMock()
    cache = AsyncMock()
    cache.get = AsyncMock(return_value=frozen)
    router = _pause_router(None, pause_registry=registry, cache=cache)
    router.decision_store = MagicMock()
    with (
        patch.dict(os.environ, {"DRY_RUN": "false"}),
        patch.object(
            router.http_client, "get", new_callable=AsyncMock, **config_read
        ) as get,
        patch.object(router.http_client, "post", new_callable=AsyncMock) as post,
        patch.object(router.http_client, "put", new_callable=AsyncMock) as put,
    ):
        handled = await router.route(
            _pause_context("shooting_star_reversal"), _pause_decision()
        )

    assert handled is True
    get.assert_awaited_once()
    router.vector_client.upsert.assert_awaited_once()
    audit = router.vector_client.upsert.await_args.kwargs["payload"]
    assert (audit["event_type"], audit["action"]) == ("decision", "pause_strategy")
    assert [call.args[0] for call in router.nats_client.publish.await_args_list] == [
        "cio.decision.audit.pause_strategy"
    ]
    router.decision_store.record.assert_called_once()

    post.assert_not_awaited()
    put.assert_not_awaited()
    cache.set.assert_not_awaited()
    registry.record_pause.assert_not_awaited()
    assert "Failed to build strategy pause payload" in caplog.text
    assert "SUCCESS: Strategy" not in caplog.text
    assert "Error applying strategy pause" not in caplog.text


@pytest.mark.asyncio
async def test_a_dry_run_pause_keeps_its_audit_record_when_the_config_read_fails():
    cache = AsyncMock()
    cache.get = AsyncMock(return_value=None)
    router = _pause_router(None, cache=cache)
    with (
        patch.dict(os.environ, {"DRY_RUN": "true"}),
        patch.object(
            router.http_client,
            "get",
            new_callable=AsyncMock,
            return_value=_config_answer(503, {}),
        ),
        patch.object(router.http_client, "post", new_callable=AsyncMock) as post,
    ):
        await router.route(_pause_context("shooting_star_reversal"), _pause_decision())
    router.vector_client.upsert.assert_awaited_once()
    post.assert_not_awaited()


def _ok_put_response():
    put_response = MagicMock(status_code=200, text="")
    put_response.json.return_value = {"success": True}
    return put_response


async def _route_realtime_pause(
    entry_expires_at, min_pause, *, status="paused", first_min=None
):
    import time as _time

    import cio.core.auto_resume as auto_resume

    registry = AsyncMock()
    registry.record_pause.return_value = PauseEntry(
        "iceberg_detector",
        "realtime-strategies",
        status,
        _time.time(),
        _time.time(),
        min_pause,
        expires_at=entry_expires_at(_time.time()),
    )
    router = _pause_router("apply", pause_registry=registry)
    started = _time.time()
    with (
        patch.object(auto_resume, "MIN_PAUSE_SECONDS", first_min or 1800),
        patch.object(
            router.http_client,
            "put",
            new_callable=AsyncMock,
            return_value=_ok_put_response(),
        ) as put,
    ):
        await router.route(_pause_context("iceberg_detector"), _pause_decision())
    return put, started, registry, auto_resume.UPSTREAM_BACKSTOP_SECONDS


@pytest.mark.asyncio
async def test_first_realtime_pause_sends_the_registry_min_pause_once_422():
    """The registry's first-pause length (patched to 900 s here) plus the backstop, sent once."""
    put, started, registry, backstop = await _route_realtime_pause(
        lambda now: now + 900, 900, first_min=900
    )
    put.assert_awaited_once()
    sent = put.await_args.kwargs["json"]["expires_at"]
    assert started + 900 + backstop - 1 <= sent <= started + 900 + backstop + 5
    assert registry.record_pause.await_args.args[0] == "iceberg_detector"


@pytest.mark.asyncio
async def test_escalated_realtime_pause_sends_the_escalated_expiry_422():
    """A flapped strategy's second pause (3600 s) reaches realtime-strategies, plus the backstop."""
    put, started, _, backstop = await _route_realtime_pause(
        lambda now: now + 3600, 3600
    )
    assert put.await_count == 2
    first, aligned = (call.kwargs["json"] for call in put.await_args_list)
    assert aligned["state"] == "paused"
    assert aligned["changed_by"] == first["changed_by"]
    assert started + 3600 + backstop - 1 <= aligned["expires_at"]
    assert aligned["expires_at"] <= started + 3600 + backstop + 5
    assert put.await_args_list[1].args[0] == (
        "http://realtime/api/v1/strategies/iceberg_detector/state"
    )


@pytest.mark.asyncio
async def test_pause_alignment_skips_past_or_non_paused_entries_422():
    put, _, _, _ = await _route_realtime_pause(lambda now: now - 60, 1800)
    put.assert_awaited_once()
    put, _, _, _ = await _route_realtime_pause(
        lambda now: now + 7200, 7200, status="gave_up"
    )
    put.assert_awaited_once()


@pytest.mark.asyncio
async def test_every_successful_realtime_pause_logs_the_sent_expiry_433(caplog):
    """petrosa-cio#433: a successful realtime pause logs the expiry realtime-strategies received."""
    with caplog.at_level("INFO"):
        put, started, registry, backstop = await _route_realtime_pause(
            lambda now: now + 1800, 1800
        )
    put.assert_awaited_once()
    # an LLM policy pause, registered only after the PUT succeeded, restarts a pause in force
    assert registry.record_pause.await_args.kwargs["restart"] is True
    sent = put.await_args.kwargs["json"]["expires_at"]
    (message,) = [
        r.getMessage() for r in caplog.records if "PAUSE_EXPIRY_SENT" in r.getMessage()
    ]
    assert f"strategy_id=iceberg_detector expires_at={sent} paused_at=" in message
    assert "min_pause_s=1800 flap_count=0 registry_status=paused" in message


class _DictStore:
    def __init__(self):
        self.values: dict[str, str] = {}

    async def get(self, key):
        return self.values.get(key)

    async def put(self, key, value):
        self.values[key] = value

    async def delete(self, key):
        self.values.pop(key, None)

    async def all(self):
        return dict(self.values)


@pytest.mark.asyncio
async def test_a_policy_pause_after_a_resume_sends_the_escalated_expiry_433():
    """petrosa-cio#433, end to end: resume, then an LLM policy pause within the window escalates."""
    import time as _time

    import cio.core.auto_resume as auto_resume
    from cio.core.auto_resume import LLMPauseRegistry

    registry = LLMPauseRegistry(_DictStore())
    now = _time.time()
    resumed = PauseEntry(
        "iceberg_detector",
        "realtime-strategies",
        "resumed",
        now - 2000,
        now - 2000,
        1800,
        resumed_at=now - 120,
    )
    await registry.put(resumed)
    router = _pause_router("apply", pause_registry=registry)
    with patch.object(
        router.http_client,
        "put",
        new_callable=AsyncMock,
        return_value=_ok_put_response(),
    ) as put:
        await router.route(_pause_context("iceberg_detector"), _pause_decision())

    entry = await registry.get("iceberg_detector")
    assert entry is not None and entry.flap_count == 1
    assert entry.min_pause_seconds == auto_resume.MIN_PAUSE_SECONDS * 2
    # petrosa-cio#435: the escalated expiry goes in the first PUT; no throttled second PUT
    put.assert_awaited_once()
    sent = put.await_args.kwargs["json"]["expires_at"]
    assert abs(sent - (entry.expires_at + auto_resume.UPSTREAM_BACKSTOP_SECONDS)) <= 2


@pytest.mark.asyncio
async def test_pause_alignment_failure_is_logged_not_raised_422(caplog):
    router = _pause_router("apply", pause_registry=AsyncMock())
    entry = PauseEntry(
        "iceberg_detector",
        "realtime-strategies",
        "paused",
        0,
        0,
        3600,
        expires_at=datetime.now(UTC).timestamp() + 3600,
    )
    payload = {"state": "paused", "expires_at": datetime.now(UTC).timestamp() + 1800}
    bad = MagicMock(status_code=503, text="")
    bad.json.return_value = {"success": False}
    with patch.object(router.http_client, "put", new_callable=AsyncMock) as put:
        put.return_value = bad
        await router._align_realtime_pause_expiry("http://u", payload, entry, "c")
        put.side_effect = TimeoutError()
        await router._align_realtime_pause_expiry("http://u", payload, entry, "c")
    messages = [
        r.getMessage()
        for r in caplog.records
        if "PAUSE_EXPIRY_ALIGN_FAILED" in r.getMessage()
    ]
    assert len(messages) == 2
    assert messages[0].endswith("status=503")
    assert messages[1].endswith("exc_type=TimeoutError")


def test_no_constant_1800_left_on_the_realtime_pause_path_422():
    import inspect
    import re

    import cio.core.router as router_module

    source = inspect.getsource(router_module.OutputRouter)
    assert not re.search(r"timestamp\(\)\s*\+\s*1800", source)


async def _route_with_registry(entry):
    """Route a realtime PAUSE_STRATEGY through a real LLMPauseRegistry holding ``entry``."""
    from cio.core.auto_resume import LLMPauseRegistry

    registry = LLMPauseRegistry(_DictStore())
    if entry is not None:
        await registry.put(entry)
    router = _pause_router("apply", pause_registry=registry)
    with patch.object(
        router.http_client,
        "put",
        new_callable=AsyncMock,
        return_value=_ok_put_response(),
    ) as put:
        await router.route(_pause_context("iceberg_detector"), _pause_decision())
    return put, registry


@pytest.mark.asyncio
async def test_a_re_pause_sends_the_escalated_expiry_in_the_first_put_435():
    """petrosa-cio#435: realtime-strategies throttles a second PUT (429), so never rely on it."""
    import time as _time

    import cio.core.auto_resume as auto_resume

    now = _time.time()
    resumed = PauseEntry(
        "iceberg_detector",
        "realtime-strategies",
        "resumed",
        now - 4000,
        now - 4000,
        3600,
        flap_count=1,
        resumed_at=now - 300,
    )
    put, registry = await _route_with_registry(resumed)

    put.assert_awaited_once()
    entry = await registry.get("iceberg_detector")
    assert entry.flap_count == 2
    assert entry.min_pause_seconds == auto_resume.MIN_PAUSE_SECONDS * 4
    sent = put.await_args.kwargs["json"]["expires_at"]
    expected = (
        now + auto_resume.MIN_PAUSE_SECONDS * 4 + auto_resume.UPSTREAM_BACKSTOP_SECONDS
    )
    assert expected - 1 <= sent <= expected + 5


@pytest.mark.asyncio
async def test_a_policy_pause_on_an_escalated_pause_sends_the_restarted_expiry_435():
    import time as _time

    import cio.core.auto_resume as auto_resume

    now = _time.time()
    paused = PauseEntry(
        "iceberg_detector",
        "realtime-strategies",
        "paused",
        now - 6000,
        now - 6000,
        7200,
        flap_count=2,
        expires_at=now + 1200,  # 20 minutes left of the escalated pause
    )
    put, registry = await _route_with_registry(paused)

    put.assert_awaited_once()
    sent = put.await_args.kwargs["json"]["expires_at"]
    expected = now + 7200 + auto_resume.UPSTREAM_BACKSTOP_SECONDS  # restarted, not cut
    assert expected - 1 <= sent <= expected + 5
    entry = await registry.get("iceberg_detector")
    assert abs(entry.expires_at + auto_resume.UPSTREAM_BACKSTOP_SECONDS - sent) <= 5


@pytest.mark.asyncio
async def test_without_a_usable_plan_the_first_pause_length_is_sent_435():
    import time as _time

    import cio.core.auto_resume as auto_resume

    first = auto_resume.MIN_PAUSE_SECONDS + auto_resume.UPSTREAM_BACKSTOP_SECONDS
    now = _time.time()
    router = _pause_router("apply", pause_registry=None)
    got = await router._planned_upstream_expiry(
        "s", "realtime-strategies", restart=True
    )
    assert abs(got - (now + first)) <= 2

    broken = AsyncMock()
    broken.plan_pause.side_effect = RuntimeError("store down")
    router = _pause_router("apply", pause_registry=broken)
    got = await router._planned_upstream_expiry(
        "s", "realtime-strategies", restart=True
    )
    assert abs(got - (now + first)) <= 2

    gave_up = AsyncMock()
    gave_up.plan_pause.return_value = PauseEntry(
        "s", "realtime-strategies", "gave_up", now, now, 7200, expires_at=now - 10
    )
    router = _pause_router("apply", pause_registry=gave_up)
    got = await router._planned_upstream_expiry(
        "s", "realtime-strategies", restart=True
    )
    assert abs(got - (now + first)) <= 2


@pytest.mark.asyncio
async def test_an_llm_unavailable_pause_keeps_the_expiry_in_force_435():
    """Review of #436: an LLM-unavailable re-touch plans restart=False, so the expiry is kept."""
    import time as _time

    import cio.core.auto_resume as auto_resume
    from cio.core.auto_resume import LLMPauseRegistry

    now = _time.time()
    registry = LLMPauseRegistry(_DictStore())
    await registry.put(
        PauseEntry(
            "iceberg_detector",
            "realtime-strategies",
            "paused",
            now - 6000,
            now - 6000,
            7200,
            flap_count=2,
            expires_at=now + 1200,
        )
    )
    router = _pause_router("apply", pause_registry=registry)
    decision = _pause_decision()
    decision.rejection_source = RejectionSource.LLM_UNAVAILABLE
    with patch.object(
        router.http_client,
        "put",
        new_callable=AsyncMock,
        return_value=_ok_put_response(),
    ) as put:
        await router.route(_pause_context("iceberg_detector"), decision)

    put.assert_awaited_once()
    sent = put.await_args.kwargs["json"]["expires_at"]
    expected = now + 1200 + auto_resume.UPSTREAM_BACKSTOP_SECONDS  # kept, not restarted
    assert abs(sent - expected) <= 2
