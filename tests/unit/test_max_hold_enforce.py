"""petrosa-cio#520: a position held past its strategy's CONFIGURED max_hold_hours gets its own EXIT_NOW."""

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cio.core.arbiter import SignalArbiter
from cio.core.execution_events_consumer import ExecutionEventsConsumer
from cio.core.open_positions import OpenPositions
from cio.core.position_review_loop import (
    MAX_HOLD_CLAIM_TIMEOUT_SECONDS,
    PositionKey,
    PositionReviewLoop,
)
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


@pytest.mark.asyncio
async def test_restored_position_ages_from_its_stored_entry_time():
    from cio.core.open_positions import OpenPosition, OpenPositions

    loop = PositionReviewLoop(runner=AsyncMock())
    entry = datetime.now(UTC) - timedelta(hours=100)
    loop.restore(
        OpenPositions(
            positions=[OpenPosition(STRATEGY, "R1", "BTCUSDT", entry)],
            ids=frozenset({"R1"}),
            unusable=0,
            complete=True,
        )
    )
    age = loop.max_hold_age_hours(PositionKey(STRATEGY, "R1"))
    assert age is not None
    assert 99.9 < age < 100.1  # not ~0 h, the time of the restart


@pytest.mark.asyncio
async def test_closes_per_cycle_limit_resets_on_every_cycle():
    loop = PositionReviewLoop(runner=AsyncMock(), interval_seconds=0.05)
    keys = [PositionKey(STRATEGY, f"P{i}") for i in range(10)]
    for k in keys:
        loop.add_position(k.strategy_id, k.position_id)
    first = [k for k in keys if loop.max_hold_claim(k)]
    assert len(first) == 5  # cycle 1: the default limit
    assert not any(loop.max_hold_claim(k) for k in keys if k not in first)
    await loop.start()
    await asyncio.sleep(0.2)  # at least one cadence tick
    await loop.stop()
    second = [k for k in keys if k not in first and loop.max_hold_claim(k)]
    assert len(second) == 5  # cycle 2: the next five


@pytest.mark.asyncio
async def test_failed_publish_is_reported_by_route_and_asked_again():
    nc = AsyncMock()
    nc.publish.side_effect = RuntimeError("nats down")
    router = OutputRouter(
        nats_client=nc, vector_client=AsyncMock(), ta_bot_url="http://ta-bot"
    )
    ctx = MagicMock(spec=TriggerContext)
    ctx.strategy_id = STRATEGY
    ctx.decision_id = "d1"
    ctx.correlation_id = "c1"
    ctx.trigger_payload = {"symbol": "BTCUSDT"}
    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        assert await router.route(ctx, _decision("P0")) is False
    nc.publish.side_effect = None
    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        assert await router.route(ctx, _decision("P0")) is True


@pytest.mark.asyncio
async def test_enforcer_releases_a_close_whose_publish_failed():
    arbiter, loop, router, enforcer = _setup(66.0, [144.0])
    router.route.side_effect = [False, True, None]
    await _review(arbiter)
    await _review(arbiter)
    assert len(_exits(router, enforcer)) == 2  # asked again after the failed publish
    await _review(arbiter)
    assert len(_exits(router, enforcer)) == 2  # once sent, never again


@pytest.mark.asyncio
async def test_capability_is_read_again_after_ten_minutes():
    # A trade engine rolled back to a version without the capability must stop the closes.
    arbiter, _loop, router, enforcer = _setup(66.0, [144.0, 144.0, 144.0])
    now = [1000.0]
    arbiter._clock = lambda: now[0]
    caps = arbiter._context_builder.client.get.return_value.json
    await _review(arbiter, "P0")
    assert len(_exits(router, enforcer)) == 1
    caps.return_value = {"capabilities": []}  # rollback
    now[0] += 599
    await _review(arbiter, "P1")
    assert len(_exits(router, enforcer)) == 2  # still the cached answer
    now[0] += 2  # past 10 min
    await _review(arbiter, "P2")
    assert len(_exits(router, enforcer)) == 2  # read again: no capability, no close
    assert arbiter._context_builder.client.get.await_count == 2


def test_claim_expires_after_timeout_when_no_close_came():
    now = [1000.0]
    loop = PositionReviewLoop(
        runner=AsyncMock(), interval_seconds=60, clock=lambda: now[0]
    )
    key = PositionKey(STRATEGY, "P0")
    loop.add_position(key.strategy_id, key.position_id)
    assert loop.max_hold_claim(key)
    loop._max_hold_sent = 0  # a new cycle
    now[0] += MAX_HOLD_CLAIM_TIMEOUT_SECONDS - 1
    assert not loop.max_hold_claim(key)  # still inside the timeout: no second order
    now[0] += 1
    assert loop.max_hold_claim(key)  # timed out and still open: asked again
    assert not loop.max_hold_claim(key)


def test_expired_reclaim_still_obeys_closes_per_cycle_limit():
    now = [0.0]
    loop = PositionReviewLoop(
        runner=AsyncMock(), interval_seconds=60, clock=lambda: now[0]
    )
    keys = [PositionKey(STRATEGY, f"P{i}") for i in range(8)]
    for k in keys:
        loop.add_position(k.strategy_id, k.position_id)
    assert sum(loop.max_hold_claim(k) for k in keys) == 5
    loop._max_hold_sent = 0
    now[0] += MAX_HOLD_CLAIM_TIMEOUT_SECONDS
    assert sum(loop.max_hold_claim(k) for k in keys) == 5


def test_claim_cleared_by_close_event_is_not_kept():
    loop = PositionReviewLoop(runner=AsyncMock(), interval_seconds=60)
    key = PositionKey(STRATEGY, "P0")
    loop.add_position(key.strategy_id, key.position_id)
    assert loop.max_hold_claim(key)
    loop.remove_position(key.strategy_id, key.position_id)
    assert key not in loop._max_hold_requested


def test_claim_refused_for_unregistered_position():
    loop = PositionReviewLoop(runner=AsyncMock(), interval_seconds=60)
    assert not loop.max_hold_claim(PositionKey(STRATEGY, "NOPE"))


def _found(*ids: str, complete: bool = True) -> OpenPositions:
    return OpenPositions(
        positions=[], ids=frozenset(ids), unusable=0, complete=complete
    )


def _expired_loop(found=None, raises=False, restored=False, reader=True):
    now = [0.0]
    read = AsyncMock(side_effect=RuntimeError("dm down") if raises else None)
    if not raises:
        read.return_value = found if found is not None else _found("P0")
    loop = PositionReviewLoop(
        runner=AsyncMock(),
        interval_seconds=60,
        clock=lambda: now[0],
        open_positions=read if reader else None,
    )
    key = PositionKey(STRATEGY, "P0")
    loop.add_position(key.strategy_id, key.position_id)
    if restored:
        loop._restored.add(key)
    assert loop.max_hold_claim(key)
    loop._max_hold_sent = 0
    now[0] += MAX_HOLD_CLAIM_TIMEOUT_SECONDS
    return loop, key, read


@pytest.mark.asyncio
async def test_retry_is_sent_only_when_the_position_is_still_open():
    loop, key, read = _expired_loop(_found("P0"))
    assert await loop.max_hold_try_claim(key)
    read.assert_awaited_once()


@pytest.mark.asyncio
async def test_retry_of_a_closed_restored_position_retires_it_and_sends_nothing():
    loop, key, _ = _expired_loop(_found("OTHER"), restored=True)
    assert not await loop.max_hold_try_claim(key)
    assert key not in loop.active_positions()
    assert key not in loop._max_hold_requested


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"found": _found("OTHER")},  # absent, but not a restored id: unclear
        {"found": _found("OTHER", complete=False), "restored": True},  # full page
        {"raises": True},  # the read failed
        {"reader": False},  # nothing to read with
    ],
)
async def test_retry_sends_nothing_when_the_state_is_unclear(kwargs):
    loop, key, _ = _expired_loop(**kwargs)
    assert not await loop.max_hold_try_claim(key)
    assert key in loop.active_positions()  # kept, asked again next cycle


@pytest.mark.asyncio
async def test_retry_flag_off_never_repeats_a_request():
    loop, key, read = _expired_loop(_found("P0"))
    with patch.dict(os.environ, {"CIO_MAX_HOLD_RETRY": "off"}):
        assert not await loop.max_hold_try_claim(key)
        assert not loop.max_hold_claim(key)
    read.assert_not_awaited()


@pytest.mark.asyncio
async def test_first_request_does_not_read_the_open_positions():
    loop, key, read = _expired_loop()
    fresh = PositionKey(STRATEGY, "P9")
    loop.add_position(fresh.strategy_id, fresh.position_id)
    assert await loop.max_hold_try_claim(fresh)
    read.assert_not_awaited()


def test_each_claim_times_out_on_its_own():
    now = [0.0]
    loop = PositionReviewLoop(
        runner=AsyncMock(), interval_seconds=60, clock=lambda: now[0]
    )
    old, new = PositionKey(STRATEGY, "OLD"), PositionKey(STRATEGY, "NEW")
    for k in (old, new):
        loop.add_position(k.strategy_id, k.position_id)
    assert loop.max_hold_claim(old)  # t=0, never retried again by anyone
    now[0], loop._max_hold_sent = 60.0, 0
    assert loop.max_hold_claim(new)
    now[0], loop._max_hold_sent = 60.0 + MAX_HOLD_CLAIM_TIMEOUT_SECONDS, 0
    assert loop.max_hold_claim(
        new
    )  # its own timeout passed; OLD's claim blocks nothing


def test_eviction_and_unfilled_retire_drop_the_claim():
    loop = PositionReviewLoop(runner=AsyncMock(), interval_seconds=60, max_positions=1)
    a = PositionKey(STRATEGY, "A")
    loop.add_position(a.strategy_id, a.position_id)
    assert loop.max_hold_claim(a)
    loop.add_position(STRATEGY, "B")  # evicts A
    assert a not in loop._max_hold_requested
    b = PositionKey(STRATEGY, "B")
    assert loop.max_hold_claim(b)
    loop.retire_unfilled(STRATEGY, "B", reason="ttl")
    assert b not in loop._max_hold_requested


def _event(**over):
    # The shape te publishes for a max hold close (tradeengine _publish_cio_exit_filled).
    payload = {
        "event_type": "filled",
        "strategy_id": STRATEGY,
        "order_id": "99123",
        "reason": "cio_exit_now",
        "reduce_only": True,
        "position_status": "closed",
        "client_order_id": "P0",
    }
    payload.update(over)
    msg = MagicMock()
    msg.subject = "execution.events.filled"
    msg.data = json.dumps(payload).encode()
    return msg


def _consumer(loop):
    return ExecutionEventsConsumer(
        nats_client=AsyncMock(),
        environment="test",
        portfolio_tracker=MagicMock(record_exit=AsyncMock()),
        position_review_loop=loop,
    )


@pytest.mark.asyncio
async def test_close_event_with_the_position_id_clears_the_claim():
    loop, key, _ = _expired_loop()
    await _consumer(loop)._handle_message(_event())
    assert key not in loop.active_positions()
    assert key not in loop._max_hold_requested


@pytest.mark.asyncio
async def test_partial_fill_event_keeps_the_claim():
    loop, key, _ = _expired_loop()
    await _consumer(loop)._handle_message(
        _event(event_type="partial_fill", position_status="partially_closed")
    )
    assert key in loop._max_hold_requested


@pytest.mark.asyncio
async def test_close_event_with_another_id_is_caught_by_the_state_check():
    # The row carries a client order id that is not the id CIO restored the position under.
    loop, key, _ = _expired_loop(_found("OTHER"), restored=True)
    await _consumer(loop)._handle_message(_event(client_order_id="CLIENT-77"))
    assert key in loop._max_hold_requested  # the event did not match
    assert not await loop.max_hold_try_claim(key)  # no second order
    assert key not in loop.active_positions()


@pytest.mark.asyncio
async def test_stuck_claim_does_not_block_the_retry_of_a_newer_one():
    now = [0.0]
    read = AsyncMock(return_value=_found("P1"))  # P0 is not listed, not restored
    loop = PositionReviewLoop(
        runner=AsyncMock(),
        interval_seconds=60,
        clock=lambda: now[0],
        open_positions=read,
    )
    p0, p1 = PositionKey(STRATEGY, "P0"), PositionKey(STRATEGY, "P1")
    for k in (p0, p1):
        loop.add_position(k.strategy_id, k.position_id)
    assert loop.max_hold_claim(p0)  # t=0
    now[0], loop._max_hold_sent = 60.0, 0
    assert loop.max_hold_claim(p1)  # t=60
    now[0], loop._max_hold_sent = 700.0, 0
    assert not await loop.max_hold_try_claim(p0)  # refused: stuck
    assert await loop.max_hold_try_claim(p1)  # not blocked by the older P0
    # the stuck one is looked at again only after another timeout
    now[0], loop._max_hold_sent = 700.0 + MAX_HOLD_CLAIM_TIMEOUT_SECONDS, 0
    read.reset_mock()
    assert not await loop.max_hold_try_claim(p0)
    read.assert_awaited_once()


@pytest.mark.asyncio
async def test_arbiter_repeats_a_close_only_through_the_state_check():
    arbiter, loop, router, enforcer = _setup(66.0, [144.0])
    now = [0.0]
    loop._clock = lambda: now[0]
    loop._open_positions = read = AsyncMock(return_value=_found("P0"))
    await _review(arbiter)
    assert len(_exits(router, enforcer)) == 1
    now[0] = MAX_HOLD_CLAIM_TIMEOUT_SECONDS
    loop._max_hold_sent = 0
    read.return_value = _found("OTHER")  # no longer open
    await _review(arbiter)
    assert len(_exits(router, enforcer)) == 1  # state check refused the repeat
    read.assert_awaited_once()
    now[0] += MAX_HOLD_CLAIM_TIMEOUT_SECONDS
    loop._max_hold_sent = 0
    read.return_value = _found("P0")
    await _review(arbiter)
    assert len(_exits(router, enforcer)) == 2  # still open: asked again


@pytest.mark.asyncio
async def test_dead_claim_and_raised_max_hold_do_not_block_an_open_newer_claim():
    arbiter, loop, router, enforcer = _setup(66.0, [144.0, 144.0, 144.0])
    now = [0.0]
    loop._clock = lambda: now[0]
    loop._open_positions = read = AsyncMock(return_value=_found("P0", "P1", "P2"))
    await _review(arbiter, "P0")  # t=0, will be dead: closed row, not restored
    now[0] = 30.0
    await _review(arbiter, "P1")  # its strategy's max hold is raised later
    now[0] = 60.0
    await _review(arbiter, "P2")  # the open, newer one
    assert len(_exits(router, enforcer)) == 3
    arbiter._context_builder.build.return_value.strategy_defaults = _defaults(200.0)
    await _review(arbiter, "P1")  # no longer over its max hold: the claim is dropped
    assert PositionKey(STRATEGY, "P1") not in loop._max_hold_requested
    arbiter._context_builder.build.return_value.strategy_defaults = _defaults(66.0)
    read.return_value = _found("P2")  # P0 and P1 are gone from the store
    now[0] = 60.0 + MAX_HOLD_CLAIM_TIMEOUT_SECONDS
    loop._max_hold_sent = 0
    await _review(arbiter, "P0")
    await _review(arbiter, "P2")
    sent = [d.position_id for d in _exits(router, enforcer)]
    # the dead claim sent nothing more; the open newer one was asked again
    assert sent == ["P0", "P1", "P2", "P2"]


def _new_cycle(loop):
    loop._max_hold_new_cycle()


@pytest.mark.asyncio
async def test_every_open_position_is_sent_at_least_once_despite_repeats():
    now = [0.0]
    keys = [PositionKey(STRATEGY, f"P{i}") for i in range(40)]
    read = AsyncMock(return_value=_found(*(k.position_id for k in keys)))
    loop = PositionReviewLoop(
        runner=AsyncMock(),
        interval_seconds=300,
        clock=lambda: now[0],
        open_positions=read,
    )
    for k in keys:
        loop.add_position(k.strategy_id, k.position_id)
    sent: dict[str, int] = {}
    for _ in range(60):  # a 300 s cycle: no close ever lands
        _new_cycle(loop)
        for k in keys:
            if await loop.max_hold_try_claim(k):
                sent[k.position_id] = sent.get(k.position_id, 0) + 1
        now[0] += 300.0
    assert len(sent) == 40
    assert max(sent.values()) <= 7  # waits 600, 1200, 2400, then 3600 s
    assert (
        max(sent.values()) - min(sent.values()) <= 3
    )  # the spread: fair, not first in order


def test_repeats_never_take_more_than_half_the_slots():
    now = [0.0]
    loop = PositionReviewLoop(runner=AsyncMock(), clock=lambda: now[0])
    keys = [PositionKey(STRATEGY, f"P{i}") for i in range(12)]
    for k in keys:
        loop.add_position(k.strategy_id, k.position_id)
    assert sum(loop.max_hold_claim(k) for k in keys[:5]) == 5
    now[0] = MAX_HOLD_CLAIM_TIMEOUT_SECONDS
    _new_cycle(loop)
    assert sum(loop.max_hold_claim(k) for k in keys[:5]) == 2  # repeats first in order
    assert sum(loop.max_hold_claim(k) for k in keys[5:]) == 3  # never asked: the rest


def test_wait_doubles_per_request_up_to_the_cap():
    now = [0.0]
    loop = PositionReviewLoop(runner=AsyncMock(), clock=lambda: now[0])
    key = PositionKey(STRATEGY, "P0")
    loop.add_position(key.strategy_id, key.position_id)
    waits = []
    for _ in range(6):
        _new_cycle(loop)
        assert loop.max_hold_claim(key)
        waits.append(loop._max_hold_wait(key))
        now[0] += loop._max_hold_wait(key) - 1
        assert not loop.max_hold_claim(key)  # one second too early
        now[0] += 1
    assert waits == [600, 1200, 2400, 3600, 3600, 3600]


def test_backoff_restarts_when_the_claim_is_cleared():
    now = [0.0]
    loop = PositionReviewLoop(runner=AsyncMock(), clock=lambda: now[0])
    key = PositionKey(STRATEGY, "P0")
    loop.add_position(key.strategy_id, key.position_id)
    assert loop.max_hold_claim(key)
    now[0] = 700.0
    _new_cycle(loop)
    assert loop.max_hold_claim(key)  # second request: wait 1200 s
    loop.max_hold_forget(key)  # no longer over its max hold
    assert loop.max_hold_claim(key)
    assert loop._max_hold_wait(key) == MAX_HOLD_CLAIM_TIMEOUT_SECONDS


@pytest.mark.asyncio
async def test_repeat_quota_is_renewed_on_every_cadence_tick():
    now = [0.0]
    loop = PositionReviewLoop(
        runner=AsyncMock(), interval_seconds=0.05, clock=lambda: now[0]
    )
    keys = [PositionKey(STRATEGY, f"P{i}") for i in range(4)]
    for k in keys:
        loop.add_position(k.strategy_id, k.position_id)
        assert loop.max_hold_claim(k)
    now[0] = MAX_HOLD_CLAIM_TIMEOUT_SECONDS
    _new_cycle(loop)
    assert sum(loop.max_hold_claim(k) for k in keys) == 2  # quota used up
    await loop.start()
    await asyncio.sleep(0.2)
    await loop.stop()
    assert sum(loop.max_hold_claim(k) for k in keys) == 2  # the tick gave it back


def test_an_unreviewed_old_claim_does_not_take_a_repeat_slot():
    now = [0.0]
    loop = PositionReviewLoop(runner=AsyncMock(), clock=lambda: now[0])
    olds = [
        PositionKey(STRATEGY, "OLD1"),
        PositionKey(STRATEGY, "OLD2"),
    ]  # nobody reviews them
    keys = [PositionKey(STRATEGY, f"P{i}") for i in range(3)]
    for k in (*olds, *keys):
        loop.add_position(k.strategy_id, k.position_id)
    assert all(loop.max_hold_claim(k) for k in olds)
    _new_cycle(loop)
    now[0] = 10.0
    for k in keys:
        assert loop.max_hold_claim(k)
    now[0] = 5000.0
    _new_cycle(loop)
    assert (
        sum(loop.max_hold_claim(k) for k in keys) == 2
    )  # the quota, not blocked by OLD
