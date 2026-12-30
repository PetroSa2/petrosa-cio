"""petrosa-cio#520: a position held past its strategy's CONFIGURED max_hold_hours gets its own EXIT_NOW."""

import json
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cio.core.arbiter import SignalArbiter
from cio.core.position_review_loop import PositionKey, PositionReviewLoop
from cio.core.router import OutputRouter
from cio.models import TriggerContext
from cio.models.context import StrategyDefaults
from cio.models.decision import DecisionResult
from cio.models.enums import ActionType

STRATEGY = "spread_liquidity"


def _defaults(max_hold: float | None) -> StrategyDefaults:
    if (
        max_hold is None
    ):  # no max_hold_hours: the 1 h code fallback, flagged not configured
        return StrategyDefaults(
            stop_loss_pct=0.02,
            take_profit_pct=0.05,
            max_hold_hours=1.0,
            max_hold_configured=False,
        )
    return StrategyDefaults(
        stop_loss_pct=0.02, take_profit_pct=0.05, max_hold_hours=max_hold
    )


def _setup(max_hold: float | None, ages_h: list[float], capable: bool = True):
    loop = PositionReviewLoop(runner=AsyncMock())
    now = datetime.now(UTC)
    for i, age in enumerate(ages_h):
        loop.add_position(
            STRATEGY, f"P{i}", "ETHUSDT", opened_at=now - timedelta(hours=age)
        )
    context = MagicMock()
    context.strategy_defaults = _defaults(max_hold)
    response = MagicMock()
    response.json.return_value = {
        "capabilities": ["exit_now_by_position_id"] if capable else []
    }
    builder = MagicMock()
    builder.build = AsyncMock(return_value=context)
    builder.client.get = AsyncMock(return_value=response)
    builder.tradeengine_url = "http://te"
    enforcer = MagicMock()
    enforcer.audit = AsyncMock(return_value=MagicMock())
    router = MagicMock()
    router.route = AsyncMock()
    router.position_review_loop = loop
    arbiter = SignalArbiter(
        MagicMock(), context_builder=builder, enforcer=enforcer, router=router
    )
    return arbiter, loop, router, enforcer


async def _review(arbiter, position_id="P0"):
    await arbiter.run_scheduled_review(PositionKey(STRATEGY, position_id), "cadence")


def _exits(router, enforcer):
    return [
        c.args[1]
        for c in router.route.await_args_list
        if c.args[1] is not enforcer.audit.return_value
    ]


@pytest.mark.asyncio
async def test_over_age_position_gets_exit_now_with_its_id():
    arbiter, _loop, router, enforcer = _setup(66.0, [144.0])
    await _review(arbiter)
    (decision,) = _exits(router, enforcer)
    assert decision.action == ActionType.EXIT_NOW
    assert decision.position_id == "P0"
    assert "max_hold_exceeded" in decision.justification
    enforcer.audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_each_over_age_position_is_closed_alone_and_young_one_stays():
    arbiter, _loop, router, enforcer = _setup(66.0, [144.0, 100.0, 2.0])
    for pid in ("P0", "P1", "P2"):
        await _review(arbiter, pid)
    assert [d.position_id for d in _exits(router, enforcer)] == ["P0", "P1"]
    enforcer.audit.assert_awaited_once()  # P2 got its normal review


@pytest.mark.asyncio
async def test_under_age_position_stays_open():
    arbiter, _loop, router, enforcer = _setup(66.0, [10.0])
    await _review(arbiter)
    assert _exits(router, enforcer) == []
    enforcer.audit.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_configured_max_hold_never_closes():
    arbiter, _loop, router, enforcer = _setup(None, [500.0])
    await _review(arbiter)
    assert _exits(router, enforcer) == []


@pytest.mark.asyncio
async def test_kill_switch_off_only_logs(monkeypatch, caplog):
    monkeypatch.setenv("CIO_MAX_HOLD_ENFORCE", "false")
    arbiter, _loop, router, enforcer = _setup(66.0, [144.0])
    with caplog.at_level("INFO"):
        await _review(arbiter)
    assert _exits(router, enforcer) == []
    assert "max_hold_exceeded.log_only" in caplog.text


@pytest.mark.asyncio
async def test_no_double_close():
    arbiter, _loop, router, enforcer = _setup(66.0, [144.0])
    await _review(arbiter)
    await _review(arbiter)
    assert len(_exits(router, enforcer)) == 1


@pytest.mark.asyncio
async def test_failed_route_allows_a_retry():
    arbiter, _loop, router, enforcer = _setup(66.0, [144.0])
    router.route.side_effect = [RuntimeError("nats down"), None]
    await _review(arbiter)
    await _review(arbiter)
    assert router.route.await_count == 2
    assert router.route.await_args.args[1].action == ActionType.EXIT_NOW


@pytest.mark.asyncio
async def test_old_tradeengine_gets_no_close():
    # An old trade engine would close every position of the strategy: CIO must not send anything.
    arbiter, _loop, router, enforcer = _setup(66.0, [144.0], capable=False)
    await _review(arbiter)
    assert _exits(router, enforcer) == []


@pytest.mark.asyncio
async def test_unreachable_tradeengine_gets_no_close():
    arbiter, _loop, router, enforcer = _setup(66.0, [144.0])
    arbiter._context_builder.client.get.side_effect = RuntimeError("down")
    await _review(arbiter)
    assert _exits(router, enforcer) == []


@pytest.mark.asyncio
async def test_closes_per_cycle_are_limited(monkeypatch):
    monkeypatch.setenv("CIO_MAX_HOLD_MAX_CLOSES_PER_CYCLE", "2")
    arbiter, loop, router, enforcer = _setup(66.0, [144.0] * 5)
    for i in range(5):
        await _review(arbiter, f"P{i}")
    assert len(_exits(router, enforcer)) == 2
    loop._max_hold_sent = 0  # the next cadence tick
    for i in range(5):
        await _review(arbiter, f"P{i}")
    assert [d.position_id for d in _exits(router, enforcer)] == ["P0", "P1", "P2", "P3"]


def test_default_limit_is_five(monkeypatch):
    from cio.core.position_review_loop import max_hold_closes_per_cycle

    monkeypatch.delenv("CIO_MAX_HOLD_MAX_CLOSES_PER_CYCLE", raising=False)
    assert max_hold_closes_per_cycle() == 5


def _decision(position_id, action=ActionType.EXIT_NOW) -> DecisionResult:
    from cio.models.enums import (
        ActivationRecommendation,
        ConfidenceLevel,
        HealthStatus,
        RegimeFit,
    )

    return DecisionResult(
        hard_blocked=False,
        ev_passes=False,
        cost_viable=False,
        regime_confidence=ConfidenceLevel.LOW,
        regime_fit=RegimeFit.NEUTRAL,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=action,
        position_id=position_id,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("position_id", ["POS-9", None])
async def test_exit_now_message_carries_the_id_only_when_set(position_id):
    nc = AsyncMock()
    router = OutputRouter(
        nats_client=nc, vector_client=AsyncMock(), ta_bot_url="http://ta-bot"
    )
    ctx = MagicMock(spec=TriggerContext)
    ctx.strategy_id = STRATEGY
    ctx.decision_id = "d1"
    ctx.correlation_id = "c1"
    ctx.trigger_payload = {"symbol": "BTCUSDT"}
    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        await router.route(ctx, _decision(position_id))
    sent = {c.args[0]: c.args[1] for c in nc.publish.call_args_list}
    body = json.loads(sent[f"cio.position.exit_now.{STRATEGY}"])
    assert body.get("position_id") == position_id
    # the audit copy and every other dump never carry it
    assert "position_id" not in json.loads(_decision("POS-9").model_dump_json())
