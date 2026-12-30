"""petrosa-cio#520: a position held past its strategy's CONFIGURED max_hold_hours is closed through EXIT_NOW."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from cio.core.arbiter import SignalArbiter
from cio.core.position_review_loop import PositionKey, PositionReviewLoop
from cio.models.context import StrategyDefaults
from cio.models.enums import ActionType

STRATEGY = "spread_liquidity"


def _defaults(max_hold: float | None) -> StrategyDefaults:
    if (
        max_hold is None
    ):  # a strategy with no max_hold_hours: the 1 h code fallback, flagged not configured
        return StrategyDefaults(
            stop_loss_pct=0.02,
            take_profit_pct=0.05,
            max_hold_hours=1.0,
            max_hold_configured=False,
        )
    return StrategyDefaults(
        stop_loss_pct=0.02, take_profit_pct=0.05, max_hold_hours=max_hold
    )


def _setup(max_hold: float | None, ages_h: list[float]):
    loop = PositionReviewLoop(runner=AsyncMock())
    now = datetime.now(UTC)
    for i, age in enumerate(ages_h):
        loop.add_position(
            STRATEGY, f"P{i}", "ETHUSDT", opened_at=now - timedelta(hours=age)
        )
    context = MagicMock()
    context.strategy_defaults = _defaults(max_hold)
    builder = MagicMock()
    builder.build = AsyncMock(return_value=context)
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


@pytest.mark.asyncio
async def test_over_age_position_is_closed_with_exit_now():
    arbiter, _loop, router, enforcer = _setup(66.0, [144.0])
    await _review(arbiter)
    router.route.assert_awaited_once()
    decision = router.route.await_args.args[1]
    assert decision.action == ActionType.EXIT_NOW
    assert "max_hold_exceeded" in decision.justification
    enforcer.audit.assert_not_awaited()


@pytest.mark.asyncio
async def test_under_age_position_stays_open():
    arbiter, _loop, router, enforcer = _setup(66.0, [10.0])
    await _review(arbiter)
    router.route.assert_awaited_once()  # the normal review routes its own decision, not an exit
    assert router.route.await_args.args[1] is enforcer.audit.return_value
    enforcer.audit.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_configured_max_hold_never_closes():
    arbiter, _loop, router, enforcer = _setup(None, [500.0])
    await _review(arbiter)
    enforcer.audit.assert_awaited_once()
    assert router.route.await_args.args[1] is enforcer.audit.return_value


@pytest.mark.asyncio
async def test_kill_switch_off_only_logs(monkeypatch, caplog):
    monkeypatch.setenv("CIO_MAX_HOLD_ENFORCE", "false")
    arbiter, _loop, router, enforcer = _setup(66.0, [144.0])
    with caplog.at_level("INFO"):
        await _review(arbiter)
    assert router.route.await_args.args[1] is enforcer.audit.return_value
    assert "max_hold_exceeded.log_only" in caplog.text


@pytest.mark.asyncio
async def test_no_double_close():
    arbiter, _loop, router, enforcer = _setup(66.0, [144.0])
    await _review(arbiter)
    await _review(arbiter)
    exits = [
        c
        for c in router.route.await_args_list
        if c.args[1] is not enforcer.audit.return_value
    ]
    assert len(exits) == 1


@pytest.mark.asyncio
async def test_younger_sibling_blocks_the_close():
    # exit_now closes every open position of the strategy, so one young position holds the old one back.
    arbiter, _loop, router, enforcer = _setup(66.0, [144.0, 2.0])
    await _review(arbiter)
    assert router.route.await_args.args[1] is enforcer.audit.return_value


@pytest.mark.asyncio
async def test_failed_route_allows_a_retry():
    arbiter, _loop, router, enforcer = _setup(66.0, [144.0])
    router.route.side_effect = [RuntimeError("nats down"), None]
    await _review(arbiter)
    await _review(arbiter)
    assert router.route.await_count == 2
    assert router.route.await_args.args[1].action == ActionType.EXIT_NOW
