"""An emergency pause ends only when a person ends it (petrosa-cio#538), and an accepted newer pause is never
undone by an automatic resume that was already on its way (petrosa-cio#545)."""

import asyncio
import json
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from cio.core import auto_resume
from cio.core.auto_resume import (
    AutoResumeLoop,
    LLMHealthTracker,
    LLMPauseRegistry,
    PauseEntry,
)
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

TA = "momentum_pulse"
REALTIME = "iceberg_detector"
OTHER = "doji_reversal"
SERVICE = {TA: "ta-bot", OTHER: "ta-bot", REALTIME: "realtime-strategies"}
BOTH = pytest.mark.parametrize("strategy_id", [REALTIME, TA])
DAY = 86400
pytestmark = pytest.mark.asyncio


class Store:
    """data-manager's pause list; it outlives a CIO restart."""

    def __init__(self) -> None:
        self.rows: dict[str, str] = {}
        self.down = False
        self.failures = 0

    def _check(self) -> None:
        self.failures -= 1
        if self.down or self.failures >= 0:
            raise httpx.ConnectError("store down")

    async def get(self, key: str) -> str | None:
        self._check()
        return self.rows.get(key)

    async def all(self) -> dict[str, str]:
        self._check()
        return dict(self.rows)

    async def put(self, key: str, value: str) -> None:
        self._check()
        self.rows[key] = value

    async def delete(self, key: str) -> None:
        self._check()
        self.rows.pop(key, None)


class Cache:
    """Redis with the two calls that the router and the loop use."""

    def __init__(self) -> None:
        self.keys: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.keys.get(key)

    async def set(self, key: str, value: str, ttl: int | None = None) -> None:
        if key.startswith("cio:freeze:"):
            self.keys[key] = value

    async def set_if_absent(self, key: str, value: str, ttl: int) -> bool:
        return True


class World:
    """Both strategy services, data-manager's list, and CIO's real router, pause list and resume loop."""

    def __init__(self) -> None:
        self.ahead = 0.0
        self.store = Store()
        self.listed = [TA, OTHER, "rsi_reversal"]
        self.old_copy: list[str] | None = None
        self.audit: list[dict[str, Any]] = []
        self.state: dict[str, Any] | None = None
        self.refuse: Callable[[httpx.Request], bool] = lambda _: False
        self.lose_answer = False
        self.state_unreadable = False
        self.reads_fail = False
        self.settings_fail = False
        self.settings_failures = 0
        self.shown: dict[str, Any] | None = None
        self.delay: Callable[[httpx.Request], float] = lambda _: 0.0
        self.writes: list[tuple[str, dict[str, Any]]] = []
        self.start_cio()

    def now(self) -> float:
        return time.time() + self.ahead

    def start_cio(self) -> None:
        """A new CIO process: only what the store holds is still known."""
        self.cache = Cache()
        self.registry = LLMPauseRegistry(self.store, clock=self.now)
        cache: Any = self.cache
        self.router = OutputRouter(
            nats_client=AsyncMock(),
            vector_client=AsyncMock(),
            ta_bot_url="http://ta-bot",
            realtime_strategies_url="http://realtime",
            data_manager_url="http://data-manager",
            cache=cache,
            pause_registry=self.registry,
        )
        self.router.http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(self._serve)
        )
        tracker = LLMHealthTracker(clock=self.now)
        self.tracker = tracker
        self.loop = AutoResumeLoop(
            self.registry,
            tracker,
            MagicMock(),
            self.router.http_client,
            {"ta-bot": "http://ta-bot", "realtime-strategies": "http://realtime"},
            cache,
            AsyncMock(),
            clock=self.now,
        )

    def _stamp(self) -> str:
        return datetime.fromtimestamp(self.now(), UTC).isoformat()

    def _expire(self) -> None:
        """What realtime-strategies does itself at the end time it was given."""
        state = self.state
        if state and state["state"] == "paused" and state["expires_at"] is not None:
            if self.now() >= state["expires_at"]:
                self.state = {
                    "state": "running",
                    "reason": "lifecycle pause expired",
                    "changed_by": "system:lifecycle-expiry",
                    "changed_at": self._stamp(),
                    "expires_at": None,
                }

    async def _serve(self, request: httpx.Request) -> httpx.Response:
        wait = self.delay(request)
        await asyncio.sleep(wait / 2)
        answer = self._answer(request)
        await asyncio.sleep(wait / 2)
        if request.method != "GET" and self.lose_answer:
            raise httpx.ReadTimeout("answer lost")
        return answer

    def _answer(self, request: httpx.Request) -> httpx.Response:
        def ok(data: Any) -> httpx.Response:
            return httpx.Response(200, json={"success": True, "data": data})

        if request.method == "GET":
            if self.reads_fail:
                return httpx.Response(503, json={"success": False, "data": None})
            if request.url.host == "data-manager":
                self.settings_failures -= 1
                if self.settings_fail or self.settings_failures >= 0:
                    return httpx.Response(503, json={"success": False, "data": None})
            if request.url.path.endswith("/audit"):
                return ok(self.audit[::-1])
            if request.url.path.endswith("/state"):
                self._expire()
                if self.shown is not None:
                    return ok(self.shown)
                if self.state is None or self.state_unreadable:
                    return ok({"state": "running", "changed_by": "default"})
                return ok(self.state)
            from_ta_bot = request.url.host == "ta-bot"
            old = self.old_copy if from_ta_bot else None
            return ok({"enabled_strategies": self.listed if old is None else old})
        body = json.loads(request.content)
        if self.refuse(request):
            return httpx.Response(200, json={"success": False, "error": {"code": "X"}})
        self.writes.append((str(request.url), body))
        if request.url.host == "realtime":
            stored = self.state or {}
            if all(stored.get(key) == body.get(key) for key in ("state", "expires_at")):
                return ok(stored)  # as the service does: nothing is stored again
            self.state = {
                "state": body["state"],
                "reason": body.get("reason"),
                "changed_by": body["changed_by"],
                "changed_at": self._stamp(),
                "expires_at": body.get("expires_at"),
            }
        else:
            self.save_list(
                body["enabled_strategies"], body["changed_by"], body["reason"]
            )
        return ok({})

    def save_list(self, listed: list[str], changed_by: str, reason: str) -> None:
        self.audit.append(
            {
                "old_config": {"enabled_strategies": self.listed},
                "new_config": {"enabled_strategies": listed},
                "changed_by": changed_by,
                "changed_at": self._stamp(),
                "reason": reason,
            }
        )
        self.listed = listed

    def is_on(self, strategy_id: str) -> bool:
        if SERVICE[strategy_id] == "ta-bot":
            return strategy_id in self.listed
        self._expire()
        return self.state is None or self.state["state"] == "running"

    def person_switches_on(self, strategy_id: str) -> None:
        if SERVICE[strategy_id] == "ta-bot":
            self.save_list([*self.listed, strategy_id], "a person", "on again")
            return
        self.state = {
            "state": "running",
            "reason": "on again",
            "changed_by": "a person",
            "changed_at": self._stamp(),
            "expires_at": None,
        }

    async def decide(self, strategy_id: str, action: ActionType) -> None:
        context = MagicMock(spec=TriggerContext)
        context.strategy_id = strategy_id
        context.decision_id = "decision"
        context.correlation_id = "correlation"
        context.trigger_payload = {"symbol": "BTCUSDT"}
        await self.router.route(
            context,
            DecisionResult(
                hard_blocked=False,
                ev_passes=True,
                cost_viable=True,
                regime_confidence=ConfidenceLevel.HIGH,
                regime_fit=RegimeFit.GOOD,
                strategy_health=HealthStatus.HEALTHY,
                activation_recommendation=ActivationRecommendation.RUN,
                action=action,
                justification="test",
                thought_trace="test",
            ),
        )

    async def emergency(self, strategy_id: str) -> None:
        await self.decide(strategy_id, ActionType.FAIL_SAFE)
        await settle()

    async def timed(self, strategy_id: str) -> None:
        self.cache.keys.clear()
        await self.decide(strategy_id, ActionType.PAUSE_STRATEGY)
        await settle()

    async def tick(self) -> None:
        for _ in range(20):
            self.tracker.record(True)
        await self.loop.tick()

    async def later(self, seconds: float = DAY) -> None:
        """Time goes by and the resume loop runs at every step of it."""
        for _ in range(8):
            self.ahead += seconds / 8
            self.cache.keys.clear()
            await self.tick()

    def told(self, strategy_id: str) -> list[str]:
        """The alerts about emergency pauses since this CIO started."""
        nats: Any = self.router.nats_client
        return [
            json.loads(call.args[1])["message"]
            for call in nats.publish.await_args_list
            if call.args[0] == f"alerts.cio.fail_safe.{strategy_id}"
        ]

    def entry(self, strategy_id: str) -> PauseEntry | None:
        raw = self.store.rows.get(strategy_id)
        return PauseEntry.from_json(raw) if raw else None


async def settle() -> None:
    for _ in range(200):
        await asyncio.sleep(0)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("CIO_REALTIME_PAUSE_MODE", "apply")
    monkeypatch.setattr(auto_resume, "FIRST_READ_WAITS", (0.0, 0.0), raising=False)
    return World()


@BOTH
async def test_a_timed_pause_ends_by_itself_without_an_emergency(
    world: World, strategy_id: str
) -> None:
    """The world above does bring a strategy back on, so the tests below can fail."""
    await world.timed(strategy_id)
    assert not world.is_on(strategy_id)
    await world.later()
    assert world.is_on(strategy_id)


@BOTH
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("gap", [0, 300, DAY])
async def test_a_later_timed_pause_does_not_end_an_emergency_pause(
    world: World, strategy_id: str, restart: bool, gap: float
) -> None:
    await world.emergency(strategy_id)
    assert not world.is_on(strategy_id)
    sent = len(world.writes)
    if restart:
        world.start_cio()
    world.ahead += gap

    await world.timed(strategy_id)
    await world.timed(strategy_id)
    assert len(world.writes) == sent
    await world.later()

    assert not world.is_on(strategy_id)
    assert len(world.writes) == sent


@BOTH
@pytest.mark.parametrize("restart", [False, True])
async def test_an_emergency_pause_removes_the_end_of_an_older_timed_pause(
    world: World, strategy_id: str, restart: bool
) -> None:
    await world.timed(strategy_id)
    world.ahead += 300
    await world.emergency(strategy_id)
    if restart:
        world.start_cio()
    await world.later()
    assert not world.is_on(strategy_id)


@BOTH
@pytest.mark.parametrize("restart", [False, True])
async def test_after_a_person_switched_it_on_timed_pauses_work_as_before(
    world: World, strategy_id: str, restart: bool
) -> None:
    await world.emergency(strategy_id)
    world.ahead += 300
    world.person_switches_on(strategy_id)
    world.ahead += 300
    if restart:
        world.start_cio()

    await world.timed(strategy_id)
    assert not world.is_on(strategy_id)
    entry = world.entry(strategy_id)
    assert entry is not None and entry.status == "paused"
    await world.later()
    assert world.is_on(strategy_id)


@BOTH
async def test_a_second_emergency_after_a_person_holds_again(
    world: World, strategy_id: str
) -> None:
    await world.emergency(strategy_id)
    world.ahead += 300
    world.person_switches_on(strategy_id)
    world.ahead += 300
    await world.emergency(strategy_id)
    await world.timed(strategy_id)
    await world.later()
    assert not world.is_on(strategy_id)


@BOTH
async def test_a_refused_emergency_pause_does_not_block_a_timed_pause_when_it_is_on(
    world: World, strategy_id: str
) -> None:
    """ta-bot's stored list names it; realtime-strategies shows a later switch-on."""
    world.refuse = lambda _: True
    await world.emergency(strategy_id)
    assert world.is_on(strategy_id)
    world.refuse = lambda _: False
    if strategy_id == REALTIME:
        world.ahead += 300
        world.person_switches_on(strategy_id)

    await world.timed(strategy_id)
    assert not world.is_on(strategy_id)
    await world.later()
    assert world.is_on(strategy_id)


async def test_after_a_refused_emergency_pause_running_without_a_time_is_doubt(
    world: World,
) -> None:
    world.refuse = lambda _: True
    await world.emergency(REALTIME)
    world.refuse = lambda _: False
    await world.timed(REALTIME)
    await _proved_off_for_good(world, REALTIME)


@BOTH
@pytest.mark.parametrize("restart", [False, True])
async def test_an_emergency_pause_whose_answer_was_lost_still_holds(
    world: World, strategy_id: str, restart: bool
) -> None:
    world.lose_answer = True
    await world.emergency(strategy_id)
    world.lose_answer = False
    assert not world.is_on(strategy_id)
    if restart:
        world.start_cio()
    await world.timed(strategy_id)
    await world.later()
    assert not world.is_on(strategy_id)


@BOTH
async def test_an_unreadable_pause_list_never_switches_on(
    world: World, strategy_id: str
) -> None:
    """The marker could not be stored, or cannot be read after a restart."""
    await world.emergency(strategy_id)
    world.start_cio()
    sent = len(world.writes)
    world.store.down = True
    await world.timed(strategy_id)
    assert len(world.writes) == sent
    world.store.down = False
    await world.later()
    assert not world.is_on(strategy_id)


@BOTH
async def test_an_unreadable_pause_list_does_not_block_a_pause_of_a_running_strategy(
    world: World, strategy_id: str
) -> None:
    world.store.down = True
    await world.timed(strategy_id)
    assert not world.is_on(strategy_id)


@BOTH
@pytest.mark.parametrize("stored", ["marker", "damaged"])
async def test_without_an_answer_from_the_service_the_emergency_pause_stays(
    world: World, strategy_id: str, stored: str
) -> None:
    await world.emergency(strategy_id)
    world.start_cio()
    if stored == "damaged":
        world.store.rows[strategy_id] = "{"
    sent = len(world.writes)
    world.reads_fail = True
    await world.timed(strategy_id)
    # A damaged entry is a doubt: realtime-strategies gets the pause without an end again.
    assert all(
        body.get("state") == "paused" and "expires_at" not in body
        for _, body in world.writes[sent:]
    )
    world.reads_fail = False
    await world.later()
    assert not world.is_on(strategy_id)


async def test_an_unreadable_state_does_not_stop_a_normal_timed_pause(
    world: World,
) -> None:
    world.reads_fail = True
    await world.timed(REALTIME)
    world.reads_fail = False
    assert not world.is_on(REALTIME)


@BOTH
async def test_an_unconfirmed_marker_waits_for_the_store(
    world: World, strategy_id: str
) -> None:
    world.store.down = world.lose_answer = True
    await world.emergency(strategy_id)
    await world.emergency(strategy_id)
    world.lose_answer = False
    await world.tick()
    assert world.entry(strategy_id) is None
    world.store.down = False
    await world.tick()
    entry = world.entry(strategy_id)
    assert entry is not None and entry.status.startswith("emergency")
    await world.timed(strategy_id)
    await world.later()
    assert not world.is_on(strategy_id)


@BOTH
async def test_a_marker_that_could_not_be_stored_is_stored_later(
    world: World, strategy_id: str
) -> None:
    await world.timed(strategy_id)
    world.store.down = True
    await world.emergency(strategy_id)
    await asyncio.sleep(0.5)
    world.store.down = False
    await world.tick()
    entry = world.entry(strategy_id)
    assert entry is not None and entry.status == "emergency"


@BOTH
async def test_an_old_timed_entry_does_not_end_an_emergency_pause_after_a_restart(
    world: World, strategy_id: str
) -> None:
    """The store was down for the whole emergency pause, then CIO restarted."""
    world.store.rows[strategy_id] = PauseEntry(
        strategy_id,
        SERVICE[strategy_id],
        "paused",
        world.now() - 60,
        world.now() - 60,
        1800,
        expires_at=world.now() + 1740,
    ).to_json()
    world.store.down = True
    await world.emergency(strategy_id)
    world.store.down = False
    world.start_cio()
    await world.later()
    assert not world.is_on(strategy_id)


async def test_a_renewal_does_not_give_an_emergency_pause_an_end(world: World) -> None:
    """As above, and the reason of the older pause is still there, so the loop renews it."""
    world.store.rows[REALTIME] = PauseEntry(
        REALTIME,
        SERVICE[REALTIME],
        "paused",
        world.now() - 60,
        world.now() - 60,
        1800,
        expires_at=world.now() + 1740,
        guarded_evidence={"nats": {"verdict": "unhealthy"}},
    ).to_json()
    world.store.down = True
    await world.emergency(REALTIME)
    world.store.down = False
    world.start_cio()
    world.loop.evaluator_subscriber = MagicMock()
    world.loop.evaluator_subscriber.pause_evidence.return_value = {"nats": {}}
    await world.later()
    world.loop.evaluator_subscriber.pause_evidence.return_value = {}
    await world.later()
    assert not world.is_on(REALTIME)


@pytest.mark.parametrize("restart", [False, True])
async def test_an_unconfirmed_emergency_pause_over_a_pause_of_a_person_holds(
    world: World, restart: bool
) -> None:
    """The service keeps the person's own reason then, so only the missing end shows it."""
    world.state = {
        "state": "paused",
        "reason": "by hand",
        "changed_by": "a person",
        "changed_at": datetime.fromtimestamp(world.now(), UTC).isoformat(),
        "expires_at": None,
    }
    world.lose_answer = True
    await world.emergency(REALTIME)
    world.lose_answer = False
    if restart:
        world.start_cio()
    await world.timed(REALTIME)
    await world.later()
    assert not world.is_on(REALTIME)


async def test_a_refused_repeat_does_not_weaken_the_accepted_emergency_pause(
    world: World,
) -> None:
    await world.emergency(REALTIME)
    world.start_cio()
    world.refuse = lambda _: True
    await world.emergency(REALTIME)
    world.refuse = lambda _: False
    world.state_unreadable = True
    await world.timed(REALTIME)
    world.state_unreadable = False
    await world.later()
    assert not world.is_on(REALTIME)


async def test_an_emergency_pause_from_before_this_change_is_found_at_the_service(
    world: World,
) -> None:
    await world.emergency(REALTIME)
    world.store.rows.clear()
    world.start_cio()
    await world.timed(REALTIME)
    await world.later()
    assert not world.is_on(REALTIME)


async def test_an_unreadable_state_is_no_proof_that_a_person_switched_it_on(
    world: World,
) -> None:
    """realtime-strategies answers "running" by default when it cannot read its own store."""
    await world.emergency(REALTIME)
    world.state_unreadable = True
    await world.timed(REALTIME)
    world.state_unreadable = False
    await world.later()
    assert not world.is_on(REALTIME)


@pytest.mark.parametrize("how", ["timed", "resume"])
async def test_an_old_copy_of_the_list_does_not_bring_another_strategy_back(
    world: World, how: str
) -> None:
    """The second ta-bot pod can answer with a list that is up to a minute old."""
    if how == "resume":
        await world.timed(OTHER)
        world.ahead += 4000
    world.old_copy = list(world.listed)
    await world.emergency(TA)
    if how == "resume":
        world.cache.keys.clear()
        await world.tick()
    else:
        await world.timed(OTHER)
        assert not world.is_on(OTHER)
    assert not world.is_on(TA)


async def test_a_slow_emergency_pause_keeps_the_old_copy_guard_for_its_full_time(
    world: World,
) -> None:
    """The pods get the new list when the pause is accepted, here 75 seconds after it was decided."""
    answer = world._answer

    def slow(request: httpx.Request) -> httpx.Response:
        if b"CRITICAL_FAIL_SAFE" in request.content:
            world.ahead += 75
            world.old_copy = list(world.listed)
        return answer(request)

    with patch.object(world, "_answer", slow):
        await world.emergency(TA)
    world.ahead += 50
    await world.timed(OTHER)
    assert not world.is_on(OTHER)
    assert not world.is_on(TA)


async def test_an_older_proof_does_not_end_a_newer_emergency_pause(
    world: World,
) -> None:
    """The service shows that a person ended the first one; a second one starts before CIO acts on that."""
    first = world.registry.begin_emergency(TA, "ta-bot")
    await world.registry.settle_emergency(first, True)
    seen = await world.registry.emergency(TA)
    assert seen is not None
    second = world.registry.begin_emergency(TA, "ta-bot")
    world.registry.end_emergency(seen)
    assert await world.registry.emergency(TA) is second


async def _proved_off_for_good(world: World, strategy_id: str) -> None:
    """A CIO that can read everything again still does not switch it on; the person was told why."""
    world.store.down = world.state_unreadable = world.settings_fail = False
    await world.later()
    await world.timed(strategy_id)
    await world.later()
    assert not world.is_on(strategy_id)


async def test_a_lost_answer_and_a_default_running_end_in_a_pause_without_an_end(
    world: World,
) -> None:
    world.lose_answer = True
    await world.emergency(REALTIME)
    world.lose_answer = False
    world.state_unreadable = True
    await world.timed(REALTIME)
    assert world.state is not None and world.state["expires_at"] is None
    assert "was not confirmed" in world.told(REALTIME)[-1]
    assert "until a person switches it on" in world.told(REALTIME)[-1]
    await _proved_off_for_good(world, REALTIME)


@pytest.mark.parametrize("old", ["running", "paused"])
async def test_an_old_answer_of_the_service_is_no_proof_after_a_lost_answer(
    world: World, old: str
) -> None:
    """The service keeps its last answer up to a minute, also when a write in between got lost."""
    before = {
        "state": old,
        "reason": "older",
        "changed_by": "someone",
        "changed_at": datetime.fromtimestamp(world.now() - 60, UTC).isoformat(),
        "expires_at": world.now() + 600 if old == "paused" else None,
    }
    world.state = dict(before)
    world.lose_answer = True
    await world.emergency(REALTIME)
    world.lose_answer = False
    with patch.object(world, "shown", before):
        await world.timed(REALTIME)
    await _proved_off_for_good(world, REALTIME)


async def test_no_good_read_since_the_start_and_a_default_running_is_doubt(
    world: World,
) -> None:
    await world.emergency(REALTIME)
    world.start_cio()
    world.store.down = world.state_unreadable = True
    await world.timed(REALTIME)
    assert "could not read its pause list" in world.told(REALTIME)[-1]
    await _proved_off_for_good(world, REALTIME)


async def test_one_short_failure_after_the_start_is_no_doubt(world: World) -> None:
    world.store.failures = 1
    await world.timed(REALTIME)
    assert not world.is_on(REALTIME)
    assert world.told(REALTIME) == []
    await world.later()
    assert world.is_on(REALTIME)


async def test_a_failed_read_after_a_good_one_is_no_doubt(world: World) -> None:
    """A strategy that was never paused always answers "running" without a time."""
    await world.tick()
    world.store.down = True
    await world.timed(REALTIME)
    assert not world.is_on(REALTIME)
    assert world.told(REALTIME) == []
    world.store.down = False
    await world.later()
    assert world.is_on(REALTIME)


@pytest.mark.parametrize("accepted", [True, False])
@pytest.mark.parametrize("restart", [False, True])
async def test_the_remembered_marker_is_the_one_last_set(
    world: World, accepted: bool, restart: bool
) -> None:
    """Accepted: nothing more is sent. Answer lost: in doubt, so it is sent again without an end."""
    await world.tick()
    world.lose_answer = not accepted
    await world.emergency(REALTIME)
    world.lose_answer = False
    if restart:
        world.start_cio()
        await world.tick()
    world.store.down = world.state_unreadable = True
    sent = len(world.writes)
    await world.timed(REALTIME)
    assert len(world.writes) == sent + (not accepted)
    await _proved_off_for_good(world, REALTIME)


async def test_a_dropped_marker_is_not_remembered(world: World) -> None:
    await world.emergency(REALTIME)
    world.start_cio()
    await world.tick()
    world.ahead += 300
    world.person_switches_on(REALTIME)
    world.store.down = True
    world.refuse = lambda _: True
    await world.timed(REALTIME)
    world.refuse = lambda _: False
    world.state_unreadable = True
    await world.timed(REALTIME)
    world.state_unreadable = False
    assert world.state is not None and world.state["expires_at"] is not None


@BOTH
async def test_the_older_memory_of_a_second_pod_does_not_end_an_emergency_pause(
    world: World, strategy_id: str
) -> None:
    """During a rollout: the old pod read the list before, and cannot read it now."""
    await world.tick()
    old_pod = world.router, world.cache
    world.start_cio()
    new_pod = world.router, world.cache
    await world.emergency(strategy_id)
    world.store.down = True
    world.router, world.cache = old_pod
    await world.timed(strategy_id)
    world.store.down = False
    await world.timed(strategy_id)
    world.router, world.cache = new_pod
    await world.later()
    assert not world.is_on(strategy_id)
    world.start_cio()
    await world.later()
    assert not world.is_on(strategy_id)


@pytest.mark.parametrize("reason", ["by hand", "CRITICAL_FAIL_SAFE: by hand"])
@pytest.mark.parametrize("store_down", [False, True])
async def test_a_pause_without_an_end_from_someone_else_is_kept(
    world: World, reason: str, store_down: bool
) -> None:
    await world.tick()
    world.state = {
        "state": "paused",
        "reason": reason,
        "changed_by": "a person",
        "changed_at": datetime.fromtimestamp(world.now(), UTC).isoformat(),
        "expires_at": None,
    }
    world.store.down = store_down
    await world.timed(REALTIME)
    world.store.down = False
    await world.later()
    assert not world.is_on(REALTIME)


@BOTH
async def test_a_remembered_marker_does_not_hide_that_a_person_switched_it_on(
    world: World, strategy_id: str
) -> None:
    await world.emergency(strategy_id)
    world.start_cio()
    await world.tick()
    world.ahead += 300
    world.person_switches_on(strategy_id)
    world.ahead += 300
    world.store.down = True
    await world.timed(strategy_id)
    assert not world.is_on(strategy_id)
    assert world.told(strategy_id) == []


@pytest.mark.parametrize("why", ["refused", "no good read"])
async def test_a_doubt_about_a_ta_bot_strategy_is_told_and_then_settled(
    world: World, why: str
) -> None:
    """Without the stored list nothing can be sent, so the person is told and the next decision tries again."""
    if why == "refused":
        world.refuse = lambda _: True
        await world.emergency(TA)
        world.refuse = lambda _: False
        world.start_cio()
    else:
        world.store.down = True
    world.settings_fail = True
    sent = len(world.writes)
    await world.timed(TA)
    assert len(world.writes) == sent
    assert "The strategy may still be trading" in world.told(TA)[-1]
    assert "the service does not show" in world.told(TA)[-1]
    world.store.down = world.settings_fail = False
    await world.timed(TA)
    assert not world.is_on(TA)


async def test_a_doubt_about_a_ta_bot_strategy_switches_it_off_for_good(
    world: World,
) -> None:
    """The stored list cannot be read at first, and can be when the pause without an end goes out."""
    world.refuse = lambda _: True
    await world.emergency(TA)
    world.refuse = lambda _: False
    world.settings_failures = 1
    await world.timed(TA)
    assert not world.is_on(TA)
    await _proved_off_for_good(world, TA)


async def test_an_empty_stored_list_does_not_show_that_a_ta_bot_strategy_is_off(
    world: World,
) -> None:
    """data-manager can answer a failed read that way."""
    world.refuse = lambda _: True
    await world.emergency(TA)
    world.start_cio()
    world.listed = []
    await world.timed(TA)
    assert "the service does not show" in world.told(TA)[-1]


async def test_a_pause_with_an_end_is_no_proof_against_a_confirmed_marker(
    world: World,
) -> None:
    """A timed pause of another CIO pod crossed the emergency pause."""
    await world.emergency(REALTIME)
    assert world.state is not None
    world.ahead += 1
    world.state |= {"expires_at": world.now() + 600, "changed_at": world._stamp()}
    sent = len(world.writes)
    await world.timed(REALTIME)
    assert len(world.writes) == sent


async def test_the_old_copy_guard_holds_while_an_emergency_pause_is_being_sent(
    world: World,
) -> None:
    world.registry.begin_emergency(TA, "ta-bot")
    world.ahead += 500
    assert world.registry.ta_bot_list_may_be_old()


async def test_a_ta_bot_marker_holds_while_only_the_stored_settings_fail(
    world: World,
) -> None:
    await world.emergency(TA)
    world.start_cio()
    world.ahead += 300
    world.settings_fail = True
    sent = len(world.writes)
    await world.timed(TA)
    assert len(world.writes) == sent


@BOTH
async def test_a_newer_pause_completed_while_the_loop_waited_keeps_its_time(
    world: World, strategy_id: str
) -> None:
    """The loop read its list, then a newer pause was sent and recorded, then the loop takes the lock."""
    await world.timed(strategy_id)
    world.ahead += 1900
    read = world.registry.all

    async def read_then_pause() -> list[PauseEntry]:
        entries = await read()
        await world.timed(strategy_id)
        world.cache.keys.clear()
        return entries

    with patch.object(world.registry, "all", read_then_pause):
        await world.tick()
    assert not world.is_on(strategy_id)


async def test_the_marker_survives_a_late_write_of_the_older_entry(
    world: World,
) -> None:
    await world.timed(TA)
    older = world.entry(TA)
    assert older is not None
    await world.emergency(TA)
    assert not await world.registry.put(replace(older, last_unavailable_at=world.now()))
    await world.registry.touch_unavailable(TA)
    entry = world.entry(TA)
    assert entry is not None and entry.status == "emergency"


async def _background() -> None:
    """Wait for what the router still does on the side: the emergency pause, its alert and its marker."""
    while others := asyncio.all_tasks() - {asyncio.current_task()}:
        await asyncio.gather(*others)


STEP = 0.01
SHIFTS = [n * STEP / 2 for n in range(-12, 13)]


async def _both_at_once(
    world: World, strategy_id: str, newer: ActionType, shift: float
) -> None:
    """An older pause is past its end; the resume loop and a newer decision start ``shift`` seconds apart."""
    await world.timed(strategy_id)
    world.ahead += 1900
    world.cache.keys.clear()
    world.delay = lambda _: STEP

    async def after(seconds: float, call: Callable[[], Any]) -> None:
        await asyncio.sleep(max(seconds, 0))
        await call()

    await asyncio.gather(
        after(-shift, world.tick),
        after(shift, lambda: world.decide(strategy_id, newer)),
    )
    await _background()
    world.delay = lambda _: 0.0


@BOTH
@pytest.mark.parametrize("shift", SHIFTS)
async def test_a_newer_accepted_pause_is_not_undone_by_a_resume_on_its_way(
    world: World, strategy_id: str, shift: float
) -> None:
    await _both_at_once(world, strategy_id, ActionType.PAUSE_STRATEGY, shift)
    assert not world.is_on(strategy_id)
    entry = world.entry(strategy_id)
    assert entry is not None and entry.status == "paused"


@BOTH
@pytest.mark.parametrize("shift", SHIFTS)
async def test_an_emergency_pause_is_not_undone_by_a_resume_on_its_way(
    world: World, strategy_id: str, shift: float
) -> None:
    await _both_at_once(world, strategy_id, ActionType.FAIL_SAFE, shift)
    assert not world.is_on(strategy_id)
    await world.later()
    assert not world.is_on(strategy_id)


@BOTH
@pytest.mark.parametrize("shift", SHIFTS)
async def test_an_emergency_pause_is_not_undone_by_a_timed_pause_on_its_way(
    world: World, strategy_id: str, shift: float
) -> None:
    world.delay = lambda _: STEP

    async def after(seconds: float, action: ActionType) -> None:
        await asyncio.sleep(max(seconds, 0))
        await world.decide(strategy_id, action)

    await asyncio.gather(
        after(-shift, ActionType.PAUSE_STRATEGY), after(shift, ActionType.FAIL_SAFE)
    )
    await _background()
    world.delay = lambda _: 0.0
    await world.later()
    assert not world.is_on(strategy_id)


@BOTH
async def test_a_refused_newer_pause_leaves_the_older_one_its_end(
    world: World, strategy_id: str
) -> None:
    await world.timed(strategy_id)
    world.refuse = lambda request: b"CIO_PAUSE" in request.content
    world.ahead += 600
    await world.timed(strategy_id)
    await world.later()
    assert world.is_on(strategy_id)


async def test_a_hanging_pause_does_not_hold_back_another_strategy(
    world: World,
) -> None:
    """Both older pauses are past their end, and the loop comes to the hanging strategy first."""
    await world.timed(REALTIME)
    await world.timed(TA)
    world.ahead += 2500
    world.cache.keys.clear()
    world.delay = lambda request: 5.0 if request.url.host == "realtime" else 0.0
    hanging = asyncio.create_task(world.decide(REALTIME, ActionType.PAUSE_STRATEGY))
    await settle()
    await asyncio.wait_for(world.tick(), 1)
    assert world.is_on(TA)
    await asyncio.wait_for(world.timed(OTHER), 1)
    assert not world.is_on(OTHER)
    hanging.cancel()


async def test_the_alert_says_that_only_a_person_ends_the_pause(world: World) -> None:
    await world.emergency(TA)
    [message] = world.told(TA)
    assert "it stays off until a person switches it on." in message
    assert "timed pause" not in message
