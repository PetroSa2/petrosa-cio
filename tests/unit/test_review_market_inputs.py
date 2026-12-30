"""Scheduled position reviews read the market of the position instead of placeholders.

The regime bodies have the shape data-manager's ``GET /analysis/regime`` returns, including the ``inputs`` block
(petrosa-data-manager#534). Only the HTTP transport is faked: the review loop, the arbiter runner, the context
builder and the router are the real ones.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from cio.clients.llm_client import MockLLMClient
from cio.core.arbiter import SignalArbiter
from cio.core.context_builder import ContextBuilder
from cio.core.orchestrator import Orchestrator
from cio.core.portfolio_tracker import PortfolioTracker
from cio.core.position_review_loop import PositionKey, PositionReviewLoop
from cio.core.router import OutputRouter
from cio.models import (
    ActionType,
    ActivationRecommendation,
    ConfidenceLevel,
    DecisionResult,
    HealthStatus,
    RegimeFit,
    TriggerType,
)
from cio.models.regime import RegimeAPIResponse, RegimeResult

PLACEHOLDER = "MARKET_SIGNALS_PLACEHOLDER_FIELDS"


def _regime_body(symbol: str, *, age_s: float = 60, **data: Any) -> dict[str, Any]:
    computed_at = datetime.now(UTC) - timedelta(seconds=age_s)
    return {
        "pair": symbol,
        "metric": "regime",
        "data": {
            "regime": "transitional",
            "volatility_level": "medium",
            "volume_level": "low",
            "trend_direction": "bearish",
            "confidence": "0.788",
            "inputs": {
                "annualized_volatility": 0.41,
                "volume_spike_ratio": 0.62,
                "rate_of_change": -2.6,
                "thresholds": {
                    "vol_high": 0.5,
                    "vol_low": 0.2,
                    "volume_high": 1.5,
                    "volume_low": 0.7,
                },
                "clarity": {"volatility": 0.6, "volume": 0.11},
                "confidence_basis": "transitional: 0.5 + 0.4 * min(clarity)",
                "held_observations": 3,
                "held_since": computed_at.isoformat(),
            },
            **data,
        },
        "metadata": {
            "timestamp": computed_at.isoformat(),
            "collection": f"analytics_{symbol}_regime",
        },
    }


class _Upstream:
    """data-manager and tradeengine behind one transport; records every request."""

    def __init__(self, regime: Any, state: dict[str, Any] | None = None) -> None:
        self.regime = regime
        self.state = state
        self.requests: list[httpx.URL] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request.url)
        if request.url.path == "/analysis/regime":
            if isinstance(self.regime, Exception):
                raise self.regime
            return httpx.Response(200, json=self.regime)
        if request.url.path == "/state" and self.state is not None:
            return httpx.Response(200, json=self.state)
        return httpx.Response(404, json={"detail": "not stored"})

    def pairs(self) -> list[str]:
        return [u.params["pair"] for u in self.requests if u.path == "/analysis/regime"]


async def _review(
    upstream: _Upstream, symbol: str | None = "ETHUSDT", *, event: bool = False
) -> Any:
    """Run one review through the real loop, arbiter and builder; return the context the enforcer saw."""
    builder = ContextBuilder(data_manager_url="http://dm", tradeengine_url="http://te")
    await builder.client.aclose()
    builder.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    enforcer = MagicMock()
    enforcer.audit = AsyncMock(return_value=MagicMock())
    router = MagicMock()
    router.route = AsyncMock()
    cache = MagicMock()
    arbiter = SignalArbiter(
        cache, context_builder=builder, enforcer=enforcer, router=router
    )
    loop = PositionReviewLoop(runner=arbiter.run_scheduled_review)
    position = MagicMock(
        strategy_id="iceberg_detector",
        position_id="pos-1",
        trigger_payload={"symbol": symbol} if symbol else {},
    )
    registrar = MagicMock(position_review_loop=loop)
    OutputRouter._register_executed_position(registrar, position, "cid")
    (key,) = loop.active_positions()
    if event:
        key = PositionKey("iceberg_detector", "pos-1")
    await loop.trigger_event(key, reason="scheduled_review_cadence")
    await builder.close()
    enforcer.audit.assert_awaited_once()
    return enforcer.audit.await_args_list[0].args[0]


def _placeholder_lines(caplog: Any) -> list[str]:
    return [r.getMessage() for r in caplog.records if PLACEHOLDER in r.getMessage()]


@pytest.mark.asyncio
@pytest.mark.parametrize("event", [False, True])
async def test_a_review_carries_the_measured_market_of_its_position(caplog, event):
    caplog.set_level(logging.WARNING)
    upstream = _Upstream(_regime_body("ETHUSDT"))
    context = await _review(upstream, event=event)

    signals = context.market_signals
    assert _placeholder_lines(caplog) == []
    assert signals.is_placeholder is False
    assert signals.degraded_fields == []
    assert signals.volatility_percentile == 0.7  # 0.41 between 0.2 and 0.5
    assert signals.trend_strength == -0.65  # -2.6%, where 2% is 0.5
    assert signals.price_action_character == "Bearish"
    assert signals.signal_summary == (
        "Position review on ETHUSDT: transitional regime, annualized volatility 41.0%, "
        "rate of change -2.60%, volume 0.62x baseline"
    )
    assert context.pre_decision_context.market_signals_available is True
    assert "market_signals" not in {
        g.surface for g in context.pre_decision_context.gaps
    }


@pytest.mark.asyncio
async def test_a_review_reads_its_own_market_with_one_regime_request():
    upstream = _Upstream(_regime_body("ETHUSDT"))
    await _review(upstream)
    assert upstream.pairs() == ["ETHUSDT"]  # not the BTCUSDT default, and no extra read
    assert not [
        u
        for u in upstream.requests
        if u.path in {"/analysis/volatility", "/analysis/trend"}
    ]


@pytest.mark.asyncio
async def test_portfolio_and_risk_inputs_of_a_review_are_unchanged():
    upstream = _Upstream(_regime_body("ETHUSDT"))
    await _review(upstream)
    state = [u for u in upstream.requests if u.host == "te"]
    assert state
    assert {u.params["symbol"] for u in state} == {"BTCUSDT"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "regime",
    [
        pytest.param(httpx.ReadTimeout(""), id="timeout"),
        pytest.param(httpx.ReadError("reset"), id="transport-error"),
        pytest.param({**_regime_body("ETHUSDT"), "data": None}, id="no-regime"),
        pytest.param(_regime_body("ETHUSDT", inputs=None), id="older-observation"),
        pytest.param(_regime_body("ETHUSDT", inputs=["bad"]), id="malformed-inputs"),
        pytest.param(_regime_body("ETHUSDT", age_s=2 * 3600), id="stale"),
    ],
)
async def test_without_measurements_the_placeholders_stay_and_are_logged_once(
    caplog, regime
):
    caplog.set_level(logging.WARNING)
    context = await _review(_Upstream(regime))
    signals = context.market_signals
    assert signals.is_placeholder is True
    assert signals.signal_summary == "Manual trigger"
    assert signals.volatility_percentile == 0.5
    assert signals.trend_strength == 0.0
    assert signals.price_action_character == "Neutral"
    assert len(_placeholder_lines(caplog)) == 1
    assert context.pre_decision_context.market_signals_available is False


@pytest.mark.asyncio
async def test_a_position_without_a_symbol_does_not_borrow_another_market():
    context = await _review(_Upstream(_regime_body("BTCUSDT")), symbol=None)
    assert context.market_signals.is_placeholder is True


@pytest.mark.asyncio
async def test_a_missing_measurement_degrades_only_its_own_field(caplog):
    caplog.set_level(logging.WARNING)
    body = _regime_body("ETHUSDT")
    body["data"]["inputs"]["annualized_volatility"] = "NaN"
    context = await _review(_Upstream(body))
    assert context.market_signals.degraded_fields == ["volatility_percentile"]
    assert context.market_signals.trend_strength == -0.65


@pytest.mark.asyncio
async def test_a_review_still_cannot_trade():
    context = await _review(_Upstream(_regime_body("ETHUSDT")))
    assert context.trigger_type == TriggerType.SCHEDULED_REVIEW
    assert "symbol" not in context.trigger_payload
    assert context.market_signals.current_price == 0.0  # the translator refuses this

    nats = AsyncMock()
    router = OutputRouter(
        nats_client=nats,
        vector_client=AsyncMock(),
        ta_bot_url="http://ta-bot",
        realtime_strategies_url="http://realtime",
        cache=AsyncMock(),
    )
    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.EXECUTE,
        justification="test",
        thought_trace="test",
    )
    with patch.object(router, "_register_executed_position") as register:
        try:
            await router.route(context, decision)
        finally:
            await router.close()
    assert decision.action == ActionType.SKIP
    register.assert_not_called()


def test_the_measurements_stay_out_of_dumps():
    regime = RegimeResult.from_api_response(
        RegimeAPIResponse.model_validate(_regime_body("ETHUSDT"))
    )
    assert (getattr(regime, "inputs", None) or {}).get("rate_of_change") == -2.6
    assert {"inputs", "trend_direction"}.isdisjoint(regime.model_dump())


def test_the_symbol_is_not_part_of_the_position_identity():
    loop = PositionReviewLoop(runner=AsyncMock())
    position = MagicMock(
        strategy_id="s", position_id="p", trigger_payload={"symbol": "ETHUSDT"}
    )
    registrar = MagicMock(position_review_loop=loop)
    OutputRouter._register_executed_position(registrar, position, "cid")
    (key,) = loop.active_positions()
    assert getattr(key, "symbol", None) == "ETHUSDT"
    # fill and close events name only the ids
    assert key == PositionKey("s", "p")
    assert loop.add_position("s", "p") is False
    assert loop.mark_filled("s", "p") is True
    assert loop.remove_position("s", "p") is True


# --- the LLM is shared with live signals: which reviews may call it -----------------------------------------


def _healthy_state() -> dict[str, Any]:
    """tradeengine ``/state`` with nothing near a limit, so only the regime decides."""
    return {
        "portfolio": {
            "gross_exposure": 0.1,
            "same_asset_pct": 0.0,
            "open_positions_count": 1,
            "net_notional_by_symbol": {},
        },
        "risk_limits": {
            "max_drawdown_pct": 0.2,
            "max_orders_global": 50,
            "max_orders_per_symbol": 5,
            "max_position_size_usd": 1000.0,
        },
        "env_stats": {
            "global_drawdown_pct": 0.0,
            "open_orders_global": 0,
            "open_orders_symbol": 0,
            "available_capital_usd": 5000.0,
        },
        "drawdown": {"from_peak_pct": 0.0, "equity_now": 5000.0, "equity_peak": 5000.0},
    }


def _balanced(symbol: str, **data: Any) -> dict[str, Any]:
    """A confident regime that blocks nothing."""
    return _regime_body(
        symbol, **{"regime": "balanced_market", "confidence": "0.85", **data}
    )


async def _decide(
    regime: Any, monkeypatch: Any, trigger: TriggerType = TriggerType.SCHEDULED_REVIEW
) -> tuple[DecisionResult, int, Any]:
    """(decision, LLM calls, portfolio tracker) for a review with this regime, through the real orchestrator."""
    monkeypatch.setenv("NURSE_USE_LLM_REASONING", "true")
    context = await _review(_Upstream(regime, _healthy_state()))
    context = context.model_copy(update={"trigger_type": trigger})
    client = MockLLMClient()
    tracker = MagicMock(wraps=PortfolioTracker())
    orchestrator = Orchestrator(llm_client=client, portfolio_tracker=tracker)
    with patch.object(client, "complete", wraps=client.complete) as complete:
        decision = await orchestrator.run(context)
    return decision, complete.await_count, tracker


UNAVAILABLE = [
    pytest.param(
        _regime_body("ETHUSDT", confidence="0.62"), "regime_low_confidence", id="low"
    ),
    pytest.param(
        {**_regime_body("SOLUSDT"), "data": None}, "regime_missing", id="no-data"
    ),
    pytest.param(httpx.ReadError("reset"), "regime_missing", id="fetch-error"),
    pytest.param(_balanced("ETHUSDT", age_s=2 * 3600), "regime_stale", id="stale"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("regime", "reason"), UNAVAILABLE)
async def test_a_review_without_a_trusted_regime_makes_no_llm_call(
    caplog, monkeypatch, regime, reason
):
    caplog.set_level(logging.INFO)
    decision, calls, tracker = await _decide(regime, monkeypatch)
    assert calls == 0
    assert decision.action == ActionType.SKIP
    assert decision.justification == (
        f"REVIEW_REGIME_UNAVAILABLE: {reason}; review skipped before the LLM"
    )
    assert decision.computed_position_size_usd == 0.0
    assert decision.drawdown is not None  # the drawdown record is kept, as on a block
    tracker.record_admit.assert_not_called()
    lines = [r for r in caplog.records if "REVIEW_REGIME_UNAVAILABLE" in r.getMessage()]
    assert len(lines) == 1


@pytest.mark.asyncio
async def test_a_review_in_a_blocking_regime_is_still_blocked_without_the_llm(
    monkeypatch,
):
    decision, calls, _ = await _decide(_regime_body("ETHUSDT"), monkeypatch)
    assert calls == 0
    assert decision.action == ActionType.BLOCK
    assert "regime_block: CHOPPY" in str(decision.hard_block_reason)


@pytest.mark.asyncio
async def test_a_review_with_a_trusted_regime_still_reaches_the_llm(monkeypatch):
    _, calls, _ = await _decide(_balanced("ETHUSDT"), monkeypatch)
    assert calls == 2  # strategy assessor and action classifier, as before


@pytest.mark.asyncio
@pytest.mark.parametrize(("regime", "reason"), UNAVAILABLE)
async def test_a_live_signal_without_a_trusted_regime_still_reaches_the_llm(
    monkeypatch, regime, reason
):
    _, calls, _ = await _decide(regime, monkeypatch, TriggerType.TRADE_INTENT)
    assert calls == 2, reason
