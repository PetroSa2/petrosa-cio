"""Unit tests for the regime source and the strategy cache in `Orchestrator.run`.

The regime is data-manager's (`context.regime`, petrosa-cio#394): no LLM regime stage runs and no regime is
cached. The strategy assessor still runs on a cold cache and is skipped on a hot one.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cio.core.orchestrator import Orchestrator
from cio.models import (
    ConfidenceLevel,
    MarketSignals,
    PnlTrend,
    PortfolioSummary,
    RegimeEnum,
    RegimeFit,
    RegimeResult,
    RiskLimits,
    StrategyDefaults,
    StrategyStats,
    TriggerContext,
    TriggerType,
    VolatilityLevel,
)


def _make_context() -> TriggerContext:
    return TriggerContext(
        correlation_id="test-persona-concurrency",
        trigger_type=TriggerType.TRADE_INTENT,
        strategy_id="test_strat",
        symbol="BTCUSDT",
        source_subject="cio.intent.trading.test_strat",
        trigger_payload={"symbol": "BTCUSDT"},
        regime=RegimeResult(
            regime=RegimeEnum.RANGING,
            regime_confidence=ConfidenceLevel.HIGH,
            volatility_level=VolatilityLevel.MEDIUM,
            primary_signal="test",
            confidence=1.0,
            fit=RegimeFit.GOOD,
            thought_trace="test",
        ),
        volatility_level=VolatilityLevel.MEDIUM,
        market_signals=MarketSignals(
            signal_summary="bullish",
            current_price=50000.0,
            volatility_percentile=0.5,
            trend_strength=0.7,
            price_action_character="stable",
        ),
        strategy_stats=StrategyStats(recent_pnl_trend=PnlTrend.NEUTRAL),
        strategy_defaults=StrategyDefaults(
            stop_loss_pct=0.02, take_profit_pct=0.04, max_hold_hours=24
        ),
        global_drawdown_pct=0.0,
        open_orders_global=0,
        open_orders_symbol=0,
        available_capital_usd=1000.0,
        portfolio=PortfolioSummary(
            gross_exposure=0.0, same_asset_pct=0.0, open_positions_count=0
        ),
        risk_limits=RiskLimits(
            max_drawdown_pct=0.1,
            max_orders_global=50,
            max_orders_per_symbol=5,
            max_position_size_usd=1000.0,
        ),
    )


def _make_strategy_result():
    from cio.models import ActivationRecommendation, HealthStatus, StrategyResult

    return StrategyResult(
        strategy_id="test_strat",
        health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        regime_fit=RegimeFit.GOOD,
        confidence=1.0,
        thought_trace="cached",
    )


def _mock_cache(regime_json: str | None, strategy_json: str | None) -> MagicMock:
    cache = MagicMock()

    async def _get(key: str):
        if key.startswith("regime:"):
            return regime_json
        if key.startswith("strategy:"):
            return strategy_json
        return None

    cache.get = AsyncMock(side_effect=_get)
    cache.set = AsyncMock()
    # #199: the context-completeness gate calls cache.delete() on every
    # healthy cycle to clear a stale streak counter — must be awaitable.
    cache.delete = AsyncMock()
    return cache


def _patched_engine_no_block():
    """Patch target for a CodeEngine that never hard-blocks and sizes 0."""
    mock_code_result = MagicMock()
    mock_code_result.hard_blocked = False
    mock_code_result.kelly_position_usd = 0.0
    return mock_code_result


@pytest.mark.asyncio
async def test_cold_strategy_runs_assessor_and_uses_context_regime():
    """Strategy not cached: the assessor runs and is cached; the classifier gets the data-manager regime."""
    with (
        patch("cio.core.orchestrator.CodeEngine") as MockEngine,
        patch("cio.core.orchestrator.StrategyAssessor") as MockStrategy,
        patch("cio.core.orchestrator.ActionClassifier") as MockClassifier,
    ):
        MockEngine.run.return_value = _patched_engine_no_block()
        strategy_result = _make_strategy_result()
        MockStrategy.return_value.assess = AsyncMock(return_value=strategy_result)
        MockClassifier.return_value.classify = AsyncMock(return_value=MagicMock())

        cache = _mock_cache(regime_json=None, strategy_json=None)
        orchestrator = Orchestrator(cache=cache)
        context = _make_context()

        await orchestrator.run(context)

        MockStrategy.return_value.assess.assert_awaited_once_with(context)
        cached_keys = {c.args[0] for c in cache.set.call_args_list}
        assert cached_keys == {f"strategy:{context.strategy_id}"}
        # Redis key family strategy:* is a 900s LLM result cache (docs/REDIS_KEYS.md).
        ttls = {c.args[0]: c.kwargs["ttl"] for c in cache.set.call_args_list}
        assert ttls[f"strategy:{context.strategy_id}"] == 900

        args, _ = MockClassifier.return_value.classify.call_args
        assert args[2] is context.regime
        assert args[3] is strategy_result


@pytest.mark.asyncio
async def test_hot_strategy_skips_assessor():
    """Strategy cached: the assessor is not invoked and nothing is cached."""
    with (
        patch("cio.core.orchestrator.CodeEngine") as MockEngine,
        patch("cio.core.orchestrator.StrategyAssessor") as MockStrategy,
        patch("cio.core.orchestrator.ActionClassifier") as MockClassifier,
    ):
        MockEngine.run.return_value = _patched_engine_no_block()
        MockClassifier.return_value.classify = AsyncMock(return_value=MagicMock())

        strategy_result = _make_strategy_result()
        cache = _mock_cache(
            regime_json=None, strategy_json=strategy_result.model_dump_json()
        )
        orchestrator = Orchestrator(cache=cache)
        context = _make_context()

        await orchestrator.run(context)

        MockStrategy.return_value.assess.assert_not_called()
        cache.set.assert_not_called()
        args, _ = MockClassifier.return_value.classify.call_args
        assert args[2] is context.regime
        assert args[3] == strategy_result


@pytest.mark.asyncio
async def test_no_regime_classifier_call_and_missing_regime_not_invented():
    """The LLM never sees a regime prompt; a missing data-manager regime reaches the classifier unchanged."""
    from cio.models.enums import RegimeEnum as R

    client = MagicMock()
    client.complete_with_schema = AsyncMock()
    with (
        patch("cio.core.orchestrator.CodeEngine") as MockEngine,
        patch("cio.core.orchestrator.StrategyAssessor") as MockStrategy,
        patch("cio.core.orchestrator.ActionClassifier") as MockClassifier,
    ):
        MockEngine.run.return_value = _patched_engine_no_block()
        MockStrategy.return_value.assess = AsyncMock(
            return_value=_make_strategy_result()
        )
        MockClassifier.return_value.classify = AsyncMock(return_value=MagicMock())
        context = _make_context().model_copy(
            update={
                "regime": RegimeResult(
                    regime=R.CHOPPY,
                    regime_confidence=ConfidenceLevel.LOW,
                    volatility_level=VolatilityLevel.MEDIUM,
                    primary_signal="timeout",
                    thought_trace="missing",
                )
            }
        )
        orchestrator = Orchestrator(client, cache=_mock_cache(None, None))

        await orchestrator.run(context)

        assert not hasattr(orchestrator, "regime_analyst")
        client.complete_with_schema.assert_not_called()
        args, _ = MockClassifier.return_value.classify.call_args
        assert args[2] is context.regime
        assert args[2].primary_signal == "timeout"
