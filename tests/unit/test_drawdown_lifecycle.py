import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import cio.core.router as router_module
from cio.core.context_builder import ContextBuilder
from cio.core.drawdown import entries_latched
from cio.core.drawdown_lifecycle import KEY, DrawdownLifecycleStore
from cio.core.router import OutputRouter
from cio.models import (
    ActionType,
    ActivationRecommendation,
    ConfidenceLevel,
    DecisionResult,
    HealthStatus,
    RegimeFit,
    TriggerContext,
)


class FakeStore:
    def __init__(self, value=None):
        self.value = value
        self.calls = []

    async def get(self, key):
        self.calls.append(("get", key))
        return self.value

    async def put(self, key, value):
        self.calls.append(("put", key, value))
        self.value = value


class FailingStore(FakeStore):
    async def put(self, key, value):
        raise RuntimeError("store unavailable")


class Decision:
    def __init__(self, event, started, resumed=None, threshold=None, reason=None):
        self.lifecycle_event = event
        self.halt_started_at = started
        self.resumed_drawdown = resumed
        self.resume_threshold = threshold
        self.reason = reason


class RecordingStore:
    def __init__(self, failure=False, value=None):
        self.saved = []
        self.failure = failure
        self.value = value

    async def load(self):
        if self.failure:
            raise RuntimeError("store unavailable")
        return self.value

    async def save(self, decision):
        if self.failure:
            raise RuntimeError("store unavailable")
        self.saved.append(decision)


@pytest.mark.asyncio
async def test_rehalt_overwrites_the_previous_episode():
    store_backend = FakeStore()
    store = DrawdownLifecycleStore(store_backend)

    await store.save(Decision("halt", 10.0))
    await store.save(Decision("resume", 10.0, 0.05, 0.061))
    await store.save(Decision("rehalt", 20.0))

    assert await store.load() == {
        "halt_started_at": 20.0,
        "resumed_drawdown": None,
        "resume_threshold": None,
    }
    assert any(call[0:2] == ("put", KEY) for call in store_backend.calls)


@pytest.mark.asyncio
async def test_rehalt_reason_persists_and_restart_loads_newest_episode():
    store_backend = FakeStore()
    store = DrawdownLifecycleStore(store_backend)

    await store.save(Decision("halt", 10.0))
    await store.save(Decision("resume", 10.0, 0.05, 0.061))
    await store.save(Decision(None, 20.0, reason="drawdown_rehalt"))

    builder = ContextBuilder.__new__(ContextBuilder)
    builder.drawdown_lifecycle_store = store
    persisted = await builder._load_drawdown_lifecycle()
    assert persisted == {
        "halt_started_at": 20.0,
        "resumed_drawdown": None,
        "resume_threshold": None,
    }
    assert (
        ContextBuilder._merge_drawdown_lifecycle(
            {"from_peak_pct": 0.07, "halt_started_at": 10.0}, persisted
        )["halt_started_at"]
        == 20.0
    )


@pytest.mark.asyncio
async def test_stale_lifecycle_write_cannot_replace_newer_rehalt():
    store_backend = FakeStore()
    store = DrawdownLifecycleStore(store_backend)

    await store.save(Decision("rehalt", 20.0))
    await store.save(Decision("halt", 10.0))

    assert await store.load() == {
        "halt_started_at": 20.0,
        "resumed_drawdown": None,
        "resume_threshold": None,
    }


@pytest.mark.asyncio
async def test_missing_or_malformed_record_is_ignored():
    cache = FakeStore()

    assert await DrawdownLifecycleStore(cache).load() is None

    cache.value = json.dumps({"gave_up_reason": json.dumps({"halt_started_at": 10.0})})

    assert await DrawdownLifecycleStore(cache).load() is None

    cache.value = "not-json"
    assert await DrawdownLifecycleStore(cache).load() is None

    cache.value = json.dumps(
        {
            "gave_up_reason": json.dumps(
                {
                    "halt_started_at": "20",
                    "resumed_drawdown": None,
                    "resume_threshold": None,
                }
            )
        }
    )
    assert await DrawdownLifecycleStore(cache).load() is None


@pytest.mark.asyncio
async def test_non_lifecycle_decision_does_not_replace_record():
    store_backend = FakeStore()
    store = DrawdownLifecycleStore(store_backend)

    await store.save(Decision(None, 99.0))

    assert store_backend.value is None


@pytest.mark.asyncio
async def test_store_write_failure_does_not_change_the_decision_path():
    store = DrawdownLifecycleStore(FailingStore())

    with pytest.raises(RuntimeError):
        await store.save(Decision("rehalt", 20.0))


def test_latest_lifecycle_overlays_only_lifecycle_fields():
    raw = {"from_peak_pct": 0.07, "halt_started_at": 10.0}
    persisted = {
        "halt_started_at": 20.0,
        "resumed_drawdown": None,
        "resume_threshold": None,
    }

    assert ContextBuilder._merge_drawdown_lifecycle(raw, persisted) == {
        "from_peak_pct": 0.07,
        "halt_started_at": 20.0,
        "resumed_drawdown": None,
        "resume_threshold": None,
    }


@pytest.mark.asyncio
async def test_router_persists_lifecycle_without_blocking_on_store_failure():
    router = OutputRouter.__new__(OutputRouter)
    store = RecordingStore()
    router.drawdown_lifecycle_store = store
    decision = Decision("rehalt", 20.0)

    assert await router._persist_drawdown_lifecycle(decision, "corr-1") is True

    assert store.saved == [decision]

    router.drawdown_lifecycle_store = RecordingStore(failure=True)
    assert await router._persist_drawdown_lifecycle(decision, "corr-2") is False


@pytest.mark.asyncio
async def test_router_route_persists_the_decision_lifecycle():
    router = OutputRouter(
        nats_client=AsyncMock(),
        vector_client=AsyncMock(),
        drawdown_lifecycle_store=AsyncMock(),
    )
    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "drawdown_test"
    context.decision_id = "decision-1"
    context.correlation_id = "corr-1"
    context.trigger_payload = {"symbol": "BTCUSDT"}
    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=ActionType.ADMIT,
        justification="",
        thought_trace="",
    )
    decision.drawdown = Decision("rehalt", 20.0)

    await router.route(context, decision)

    router.drawdown_lifecycle_store.save.assert_awaited_once_with(decision.drawdown)


@pytest.mark.asyncio
async def test_context_loads_lifecycle_and_ignores_store_failure():
    builder = ContextBuilder.__new__(ContextBuilder)
    lifecycle = {
        "halt_started_at": 20.0,
        "resumed_drawdown": None,
        "resume_threshold": None,
    }
    builder.drawdown_lifecycle_store = RecordingStore(value=lifecycle)

    assert await builder._load_drawdown_lifecycle() == lifecycle

    builder.drawdown_lifecycle_store = RecordingStore(failure=True)
    assert await builder._load_drawdown_lifecycle() is None

    builder.drawdown_lifecycle_store = None
    assert await builder._load_drawdown_lifecycle() is None


def _route_fixture(save_side_effect, payload=None, action=ActionType.EXECUTE):
    store = AsyncMock()
    store.save.side_effect = save_side_effect
    router = OutputRouter(
        nats_client=AsyncMock(),
        vector_client=AsyncMock(),
        drawdown_lifecycle_store=store,
    )
    context = MagicMock(spec=TriggerContext)
    context.strategy_id = "drawdown_test"
    context.decision_id = "decision-1"
    context.correlation_id = "corr-1"
    context.trigger_payload = payload or {"symbol": "BTCUSDT"}
    decision = DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=action,
        justification="",
        thought_trace="",
    )
    decision.drawdown = Decision("resume", 20.0)  # type: ignore[assignment]
    return router, store, context, decision


@pytest.fixture
def fast_backoff(monkeypatch):
    monkeypatch.setattr(router_module, "DRAWDOWN_LIFECYCLE_SAVE_BACKOFF_SECONDS", 0)


@pytest.mark.asyncio
async def test_route_retries_lifecycle_save_and_recovers(fast_backoff):
    router, store, context, decision = _route_fixture([RuntimeError("x"), None])
    with patch.object(router_module, "reset_drawdown_lifecycle") as reset:
        await router.route(context, decision)
    assert store.save.await_count == 2
    reset.assert_not_called()
    assert decision.action != ActionType.SKIP


@pytest.mark.asyncio
async def test_route_holds_entries_and_discards_step_when_save_keeps_failing(
    fast_backoff, caplog
):
    router, store, context, decision = _route_fixture(RuntimeError("x"))
    with (
        patch.object(router_module, "reset_drawdown_lifecycle") as reset,
        caplog.at_level(logging.ERROR),
    ):
        await router.route(context, decision)
    assert store.save.await_count == 3
    reset.assert_called_once()
    assert decision.action == ActionType.SKIP
    assert "new entries held" in caplog.text
    assert "decision not routed" not in caplog.text


@pytest.mark.asyncio
async def test_route_counts_metric_when_save_keeps_failing(fast_backoff):
    router, store, context, decision = _route_fixture(RuntimeError("x"))
    with patch("cio.core.metrics.AUTO_RESUME_EVENTS") as events:
        await router.route(context, decision)
    events.add.assert_called_once_with(1, {"result": "drawdown_lifecycle_save_failed"})


@pytest.mark.asyncio
async def test_route_does_not_hold_closing_intent_when_save_fails(fast_backoff):
    router, store, context, decision = _route_fixture(
        RuntimeError("x"), payload={"symbol": "BTCUSDT", "reduce_only": True}
    )
    await router.route(context, decision)
    assert decision.action == ActionType.EXECUTE


@pytest.mark.asyncio
async def test_first_halt_save_failure_latches_entries_until_a_save_lands(
    fast_backoff,
):
    router, store, context, decision = _route_fixture(RuntimeError("x"))
    await router.route(context, decision)
    assert entries_latched()

    # Store still down on the next route: the pending halt is retried and the latch stays.
    store.save.side_effect = RuntimeError("still down")
    _, _, context2, decision2 = _route_fixture(None)
    await router.route(context2, decision2)
    assert entries_latched()

    # Store recovers: the pending step lands and the latch is released.
    store.save.side_effect = None
    await router.route(context2, decision2)
    assert not entries_latched()
    assert router._pending_lifecycle is None


@pytest.mark.asyncio
async def test_store_load_failure_latches_entries_until_a_load_succeeds():
    builder = ContextBuilder.__new__(ContextBuilder)
    builder.drawdown_lifecycle_store = RecordingStore(failure=True)
    assert await builder._load_drawdown_lifecycle() is None
    assert entries_latched()

    builder.drawdown_lifecycle_store = RecordingStore(value=None)
    await builder._load_drawdown_lifecycle()
    assert not entries_latched()
