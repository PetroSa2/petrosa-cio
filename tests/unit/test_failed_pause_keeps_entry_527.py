"""petrosa-cio#527: a pause that was not applied keeps the auto-resume entry of the older pause."""

import dataclasses
import os
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cio.core.auto_resume import LLMPauseRegistry, PauseEntry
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
from cio.models.enums import RejectionSource

NOW = 1_800_000_000.0
TA_BOT = "shooting_star_reversal"
REALTIME = "iceberg_detector"


class _Store:
    def __init__(self):
        self.rows: dict[str, str] = {}

    async def get(self, key):
        return self.rows.get(key)

    async def put(self, key, value):
        self.rows[key] = value

    async def delete(self, key):
        self.rows.pop(key, None)


def _answer(status_code=200, body=None):
    answer = MagicMock(status_code=status_code, text="")
    answer.json.return_value = body if body is not None else {"success": True}
    return answer


def _config():
    return _answer(
        body={
            "success": True,
            "data": {"enabled_strategies": [TA_BOT, "doji_reversal"]},
        }
    )


def _older(strategy_id=TA_BOT, service="ta-bot", **changes):
    """An older pause in force, as the registry stores it: 10 of its 30 minutes are over."""
    entry = PauseEntry(
        strategy_id,
        service,
        "paused",
        NOW - 600,
        NOW - 600,
        1800,
        expires_at=NOW + 1200,
        next_recheck_at=NOW + 1200,
        pause_reason="older pause",
        guarded_evidence={"nats": {"verdict": "unhealthy"}},
        renewal_count=2,
    )
    return dataclasses.replace(entry, **changes)


async def _pause(
    older,
    *,
    read=None,
    save=None,
    locked=False,
    action=ActionType.PAUSE_STRATEGY,
    source=None,
):
    """Route one policy pause over ``older``; returns the stored entry before and after."""
    store = _Store()
    registry = LLMPauseRegistry(store, clock=lambda: NOW)
    await registry.put(older)
    before = store.rows[older.strategy_id]
    cache = AsyncMock()
    cache.get = AsyncMock(return_value="LOCKED" if locked else None)
    context = MagicMock(spec=TriggerContext)
    context.strategy_id = older.strategy_id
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
        justification="pause it",
        thought_trace="test",
        rejection_source=source,
    )
    with patch.dict(
        os.environ, {"DRY_RUN": "false", "CIO_REALTIME_PAUSE_MODE": "apply"}
    ):
        router = OutputRouter(
            nats_client=AsyncMock(),
            vector_client=AsyncMock(),
            ta_bot_url="http://ta-bot",
            realtime_strategies_url="http://realtime",
            cache=cache,
            pause_registry=registry,
        )
        client = router.http_client
        save = save or {"return_value": _answer()}
        with (
            patch.object(
                client,
                "get",
                new_callable=AsyncMock,
                **(read or {"return_value": _config()}),
            ),
            patch.object(client, "post", new_callable=AsyncMock, **save) as post,
            patch.object(client, "put", new_callable=AsyncMock, **save) as put,
        ):
            await router.route(context, decision)
    return before, store.rows.get(older.strategy_id), post, put


_REFUSED = {
    "success": False,
    "error": {"code": "CONFIG_UNAVAILABLE", "message": "not saved"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize("flap_count", [0, 1])
@pytest.mark.parametrize(
    ("fault", "saves"),
    [
        pytest.param({"read": {"return_value": _answer(503, {})}}, 0, id="config-read"),
        pytest.param(
            {"save": {"return_value": _answer(200, _REFUSED)}}, 1, id="refused"
        ),
        pytest.param({"save": {"side_effect": TimeoutError()}}, 1, id="save-raises"),
        pytest.param({"locked": True}, 0, id="locked"),
    ],
)
async def test_a_pause_that_was_not_applied_keeps_the_older_entry(
    fault, saves, flap_count
):
    before, after, post, _ = await _pause(_older(flap_count=flap_count), **fault)

    assert post.await_count == saves
    assert after == before


@pytest.mark.asyncio
async def test_a_refused_realtime_pause_keeps_the_older_entry():
    before, after, _, put = await _pause(
        _older(REALTIME, "realtime-strategies"),
        save={"return_value": _answer(429, {})},
    )

    put.assert_awaited_once()
    assert after == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("older", "expected"),
    [
        pytest.param(
            {},
            {"flap_count": 0, "min_pause_seconds": 1800},
            id="paused",
        ),
        pytest.param(
            {"flap_count": 1, "min_pause_seconds": 3600},
            {
                "flap_count": 1,
                "min_pause_seconds": 3600,
                "renewal_count": 2,
                "guarded_evidence": {"nats": {"verdict": "unhealthy"}},
            },
            id="flapped",
        ),
        pytest.param(
            {"status": "gave_up", "gave_up_at": NOW - 60, "attempts": 3},
            {"flap_count": 0, "min_pause_seconds": 1800},
            id="gave-up",
        ),
    ],
)
async def test_an_accepted_pause_leaves_the_same_entry_as_before(older, expected):
    _, after, post, _ = await _pause(_older(**older))

    post.assert_awaited_once()
    expires_at = NOW + expected["min_pause_seconds"]
    assert PauseEntry.from_json(after) == dataclasses.replace(
        PauseEntry(
            TA_BOT,
            "ta-bot",
            "paused",
            NOW,
            NOW,
            1800,
            expires_at=expires_at,
            next_recheck_at=expires_at,
            pause_reason="automated pause",
        ),
        **expected,
    )


@pytest.mark.asyncio
async def test_a_realtime_pause_over_a_gave_up_entry_sends_a_full_expiry_once():
    """The old entry is still stored when the expiry is planned; its past expiry is not sent."""
    started = time.time()
    _, after, _, put = await _pause(
        _older(REALTIME, "realtime-strategies", status="gave_up", expires_at=1.0)
    )

    assert put.await_args_list[0].kwargs["json"]["expires_at"] >= started + 1800
    entry = PauseEntry.from_json(after)
    assert entry is not None and entry.status == "paused"


@pytest.mark.asyncio
@pytest.mark.parametrize("flap_count", [0, 1])
async def test_an_emergency_pause_still_ends_the_older_entry_first(flap_count):
    _, after, _, _ = await _pause(
        _older(flap_count=flap_count),
        read={"side_effect": TimeoutError()},
        action=ActionType.FAIL_SAFE,
    )

    entry = PauseEntry.from_json(after) if after is not None else None
    assert entry is None or entry.status.startswith("emergency")


@pytest.mark.asyncio
@pytest.mark.parametrize("save", [None, {"return_value": _answer(200, _REFUSED)}])
async def test_an_llm_unavailable_pause_still_only_refreshes_the_older_entry(save):
    older = _older()
    _, after, _, _ = await _pause(
        older, save=save, source=RejectionSource.LLM_UNAVAILABLE
    )

    entry = PauseEntry.from_json(after)
    assert entry is not None
    assert entry.last_unavailable_at == NOW
    assert (entry.paused_at, entry.expires_at, entry.renewal_count) == (
        older.paused_at,
        older.expires_at,
        older.renewal_count,
    )
