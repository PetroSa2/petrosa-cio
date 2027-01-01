import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

import cio.core.auto_resume as auto_resume_module
from cio.core.auto_resume import (
    HEALTH_PROBE_PROMPT_ID,
    HEALTH_PROBE_SYSTEM_PROMPT,
    MAX_ATTEMPTS,
    MAX_FLAPS,
    MAX_PAUSE_SECONDS,
    UPSTREAM_BACKSTOP_SECONDS,
    AutoResumeLoop,
    LLMHealthTracker,
    LLMPauseRegistry,
    PauseEntry,
    build_resume_request,
    instrument_llm_health,
)
from cio.models.enums import RejectionSource
from cio.models.llm import RawLLMResponse


class FakeClock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeCache:
    def __init__(self):
        self.hashes: dict[str, str] = {}
        self.values: dict[str, str] = {}
        self.lock_ttls: dict[str, int] = {}

    async def get(self, key: str):
        return self.values.get(key) or self.hashes.get(key)

    async def set_if_absent(self, key: str, value: str, ttl: int):
        if key in self.values:
            return False
        self.values[key] = value
        self.lock_ttls[key] = ttl
        return True

    async def all(self):
        return dict(self.hashes)

    async def put(self, key: str, value: str):
        self.hashes[key] = value

    async def delete(self, key: str):
        self.hashes.pop(key, None)


def response(status_code: int, body: dict):
    result = MagicMock(status_code=status_code, text="")
    result.json.return_value = body
    return result


def app_audit_item(strategy_id: str, changed_by: str, changed_at, *, removed=True):
    """A ta-bot application-audit record that removes (or restores) one strategy (#437)."""
    on, off = (
        {"enabled_strategies": [strategy_id, "other"]},
        {"enabled_strategies": ["other"]},
    )
    return {
        "changed_by": changed_by,
        "changed_at": changed_at,
        "old_config": on if removed else off,
        "new_config": off if removed else on,
    }


def raw_response(content: str = "{}", error: str | None = None):
    return RawLLMResponse(
        prompt_id="test",
        content=content,
        error=error,
        model="test",
        input_tokens=1,
        output_tokens=1,
        latency_ms=1,
    )


def healthy_tracker(clock: FakeClock) -> LLMHealthTracker:
    tracker = LLMHealthTracker(clock=clock)
    for _ in range(10):
        tracker.record(True)
    return tracker


def test_health_tracker_and_reason_code():
    clock = FakeClock()
    tracker = LLMHealthTracker(clock=clock)
    for _ in range(9):
        tracker.record(True)
    assert tracker.is_healthy() is False
    tracker.record(True)
    assert tracker.is_healthy() is True
    assert RejectionSource.LLM_UNAVAILABLE.value == "llm_unavailable"


def test_health_tracker_ratio_tail_and_expiry():
    clock = FakeClock()
    tracker = LLMHealthTracker(clock=clock)
    for ok in [True] * 8 + [False] * 2:
        tracker.record(ok)
    assert tracker.success_ratio() == 0.8
    assert tracker.is_healthy() is False
    tracker.record(True)
    tracker.record(True)
    tracker.record(True)
    assert tracker.is_healthy() is False
    clock.now += 601
    assert tracker.sample_count() == 0
    assert tracker.success_ratio() == 0.0


def test_auto_resume_enabled_reads_flag(monkeypatch):
    from cio.core.auto_resume import auto_resume_enabled

    monkeypatch.setenv("CIO_AUTO_RESUME_ENABLED", "off")
    assert auto_resume_enabled() is False
    monkeypatch.setenv("CIO_AUTO_RESUME_ENABLED", "YES")
    assert auto_resume_enabled() is True


@pytest.mark.asyncio
async def test_instrument_llm_health_records_errors_and_reraises():
    clock = FakeClock()
    tracker = LLMHealthTracker(clock=clock)

    class Client:
        async def complete(self, prompt_id, system_prompt, user_context):
            raise RuntimeError("transport")

    client = Client()
    instrument_llm_health(client, tracker)
    with pytest.raises(RuntimeError):
        await client.complete("p", "s", {})
    assert tracker.sample_count() == 1


def test_pause_entry_rejects_invalid_json():
    assert PauseEntry.from_json(123) is None
    assert PauseEntry.from_json("[]") is None
    assert PauseEntry.from_json("not-json") is None


@pytest.mark.asyncio
async def test_registry_touches_removes_and_swallows_cache_errors():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    await registry.record_pause("doji", "ta-bot")
    clock.now += 100
    await registry.touch_unavailable("doji")
    entry = await registry.get("doji")
    assert entry is not None and entry.last_unavailable_at == clock.now
    await registry.remove("doji", "test")
    assert await registry.get("doji") is None

    class BrokenCache:
        async def hget(self, *args):
            raise RuntimeError("down")

        async def hset(self, *args):
            raise RuntimeError("down")

        async def hdel(self, *args):
            raise RuntimeError("down")

        async def hgetall(self, *args):
            raise RuntimeError("down")

        async def get(self, *args):
            raise RuntimeError("down")

        async def all(self, *args):
            raise RuntimeError("down")

        async def put(self, *args):
            raise RuntimeError("down")

        async def delete(self, *args):
            raise RuntimeError("down")

    broken = LLMPauseRegistry(BrokenCache(), clock=clock)
    await broken.record_pause("doji", "ta-bot")
    await broken.touch_unavailable("doji")
    await broken.remove("doji", "test")
    assert await broken.all() == []


@pytest.mark.asyncio
async def test_registry_skips_bad_entries_and_handles_internal_errors():
    clock = FakeClock()
    cache = FakeCache()
    cache.hashes["bad"] = "{}"
    registry = LLMPauseRegistry(cache, clock=clock)
    assert await registry.all() == []
    registry.get = AsyncMock(side_effect=RuntimeError("boom"))
    await registry.touch_unavailable("doji")
    await registry.record_pause("doji", "ta-bot")
    await registry.remove("doji", "test")

    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    entry = PauseEntry("doji", "ta-bot", "gave_up", 0, 0, 1800)
    await registry.put(entry)
    await registry.record_pause("doji", "ta-bot")
    assert (await registry.get("doji")).status == "gave_up"

    class ListCache(FakeCache):
        async def hgetall(self, key):
            return []

        async def all(self):
            return []

    assert await LLMPauseRegistry(ListCache(), clock=clock).all() == []

    await registry.record_pause("doji", "ta-bot")
    await registry.record_pause("doji", "ta-bot")
    assert (await registry.get("doji")).last_unavailable_at == clock.now


def test_build_resume_request_shape():
    method, url, payload = build_resume_request("http://ta-bot", "doji", 0)
    assert method == "POST"
    assert url.endswith("/api/v1/strategies/doji/config")
    assert payload["parameters"] == {"enabled": True}
    assert payload["changed_by"] == "petrosa-cio:resume:doji"
    assert payload["validate_only"] is False
    assert payload["reason"].startswith("CIO_AUTO_RESUME: ")


def test_build_realtime_resume_request_shape():
    method, url, payload = build_resume_request(
        "http://realtime", "iceberg_detector", 0, "realtime-strategies"
    )
    assert method == "PUT"
    assert url.endswith("/api/v1/strategies/iceberg_detector/state")
    assert payload["state"] == "running"
    assert payload["changed_by"] == "petrosa-cio:lifecycle:iceberg_detector"


@pytest.mark.asyncio
async def test_registry_records_pause_and_counts_flap():
    clock = FakeClock()
    registry = LLMPauseRegistry(FakeCache(), clock=clock)
    await registry.record_pause("doji", "ta-bot")
    entry = await registry.get("doji")
    assert entry is not None
    assert entry.min_pause_seconds == 1800
    clock.now += 1000
    entry.status = "resumed"
    entry.resumed_at = clock.now - 100
    await registry.put(entry)
    await registry.record_pause("doji", "ta-bot")
    entry = await registry.get("doji")
    assert entry is not None
    assert entry.flap_count == 1
    assert entry.min_pause_seconds == 3600


@pytest.mark.asyncio
async def test_registry_records_expiry_and_next_recheck_for_every_pause():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)

    entry = await registry.record_pause(
        "iceberg_detector",
        "realtime-strategies",
        reason="guarded evaluator unhealthy",
        guarded_evidence={"ingest": {"verdict": "unhealthy"}},
    )

    assert entry is not None
    assert entry.expires_at == 2800
    assert entry.next_recheck_at == 2800
    assert entry.guarded_evidence == {"ingest": {"verdict": "unhealthy"}}


@pytest.mark.asyncio
async def test_registry_retries_failed_writes_and_surfaces_final_failure(
    caplog, monkeypatch
):
    class FlakyStore(FakeCache):
        def __init__(self):
            super().__init__()
            self.calls = 0

        async def put(self, key, value):
            self.calls += 1
            if self.calls < 3:
                raise RuntimeError("temporary outage")
            await super().put(key, value)

    store = FlakyStore()
    registry = LLMPauseRegistry(store)

    assert await registry.put(PauseEntry("doji", "ta-bot", "paused", 0, 0, 1800))
    assert store.calls == 3

    class BrokenStore(FakeCache):
        async def put(self, key, value):
            raise RuntimeError("permanent outage")

    caplog.set_level("ERROR")
    assert not await LLMPauseRegistry(BrokenStore()).put(
        PauseEntry("doji", "ta-bot", "paused", 0, 0, 1800)
    )
    assert "AUTO_RESUME_REGISTRY_ERROR op=put" in caplog.text

    monkeypatch.setattr(auto_resume_module, "REGISTRY_WRITE_MAX_ATTEMPTS", 0)
    assert not await LLMPauseRegistry(FlakyStore()).put(
        PauseEntry("doji", "ta-bot", "paused", 0, 0, 1800)
    )

    monkeypatch.setattr(auto_resume_module, "REGISTRY_WRITE_MAX_ATTEMPTS", 3)
    broken_registry = LLMPauseRegistry(BrokenStore())
    assert await broken_registry.record_pause("doji", "ta-bot") is None
    assert not await broken_registry.renew_pause(
        PauseEntry("doji", "ta-bot", "paused", 0, 0, 1800),
        reason="still unhealthy",
        guarded_evidence={"ingest": {"verdict": "unhealthy"}},
    )


@pytest.mark.asyncio
async def test_expired_pause_does_not_emit_renewal_when_registry_write_fails():
    clock = FakeClock()
    registry = AsyncMock()
    registry.renew_pause.return_value = False
    evaluator = MagicMock()
    evaluator.pause_evidence.return_value = {
        "ingest": {"verdict": "unhealthy"},
    }
    loop = AutoResumeLoop(
        registry,
        healthy_tracker(clock),
        MagicMock(),
        MagicMock(),
        {"realtime-strategies": "http://realtime"},
        MagicMock(),
        AsyncMock(),
        evaluator_subscriber=evaluator,
        clock=clock,
    )

    assert not await loop._recheck_guarded_reasons(
        PauseEntry(
            "iceberg_detector",
            "realtime-strategies",
            "paused",
            0,
            0,
            1800,
            guarded_evidence={"ingest": {"verdict": "unhealthy"}},
        )
    )
    loop.nats_client.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_expired_pause_renews_when_guarded_evidence_persists():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    await registry.put(
        PauseEntry(
            "iceberg_detector",
            "realtime-strategies",
            "paused",
            0,
            0,
            1800,
            expires_at=0,
            guarded_evidence={"ingest": {"verdict": "unhealthy"}},
        )
    )
    subscriber = MagicMock()
    subscriber.pause_evidence.return_value = {
        "ingest": {"verdict": "unhealthy", "reason": "still stale"}
    }
    loop = AutoResumeLoop(
        registry,
        healthy_tracker(clock),
        MagicMock(),
        MagicMock(),
        {"realtime-strategies": "http://strategies"},
        cache,
        AsyncMock(),
        evaluator_subscriber=subscriber,
        clock=clock,
    )

    await loop.tick()

    saved = await registry.get("iceberg_detector")
    assert saved is not None
    assert saved.renewal_count == 1
    assert saved.expires_at == 2800
    assert saved.guarded_evidence["ingest"]["reason"] == "still stale"


@pytest.mark.asyncio
async def test_expired_pause_resumes_when_guarded_evidence_clears():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    await registry.put(
        PauseEntry(
            "iceberg_detector",
            "realtime-strategies",
            "paused",
            0,
            0,
            0,
            expires_at=0,
            guarded_evidence={"ingest": {"verdict": "unhealthy"}},
        )
    )
    subscriber = MagicMock()
    subscriber.pause_evidence.return_value = {}
    http = MagicMock()
    http.get = AsyncMock(
        return_value=response(
            200,
            {
                "success": True,
                "data": {
                    "state": "paused",
                    "changed_by": "petrosa-cio:lifecycle:iceberg_detector",
                },
            },
        )
    )
    http.request = AsyncMock(return_value=response(200, {"success": True}))
    nats = AsyncMock()
    loop = AutoResumeLoop(
        registry,
        healthy_tracker(clock),
        MagicMock(),
        http,
        {"realtime-strategies": "http://strategies"},
        cache,
        nats,
        evaluator_subscriber=subscriber,
        clock=clock,
    )

    await loop.tick()

    saved = await registry.get("iceberg_detector")
    assert saved is not None and saved.status == "resumed"
    assert http.request.await_count == 1
    assert nats.publish.await_args.args[0] == (
        "cio.lifecycle.pause.resumed.iceberg_detector"
    )


@pytest.mark.asyncio
async def test_expired_ta_pause_restores_runtime_allowlist():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    await registry.put(
        PauseEntry(
            "hammer_reversal_pattern",
            "ta-bot",
            "paused",
            0,
            0,
            0,
            expires_at=0,
            guarded_evidence={"ingest": {"verdict": "unhealthy"}},
        )
    )
    subscriber = MagicMock()
    subscriber.pause_evidence.return_value = {}
    http = MagicMock()
    http.get = AsyncMock(
        side_effect=[
            response(
                200,
                {
                    "success": True,
                    "data": [
                        app_audit_item(
                            "hammer_reversal_pattern",
                            "petrosa-cio:hammer_reversal_pattern",
                            datetime.fromtimestamp(0, UTC).isoformat(),
                        )
                    ],
                },
            ),
            response(
                200,
                {"success": True, "data": {"enabled_strategies": ["momentum_pulse"]}},
            ),
        ]
    )
    http.request = AsyncMock(return_value=response(200, {"success": True}))
    loop = AutoResumeLoop(
        registry,
        healthy_tracker(clock),
        MagicMock(),
        http,
        {"ta-bot": "http://ta-bot"},
        cache,
        AsyncMock(),
        evaluator_subscriber=subscriber,
        clock=clock,
    )

    await loop.tick()

    saved = await registry.get("hammer_reversal_pattern")
    assert saved is not None and saved.status == "resumed"
    http.request.assert_awaited_once()
    assert http.request.await_args.args[:2] == (
        "POST",
        "http://ta-bot/api/v1/config/application",
    )
    assert http.request.await_args.kwargs["json"]["enabled_strategies"] == [
        "momentum_pulse",
        "hammer_reversal_pattern",
    ]


@pytest.mark.asyncio
async def test_gave_up_pause_is_not_retried_after_backoff():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    entry = PauseEntry(
        "inside_bar_breakout",
        "ta-bot",
        "gave_up",
        0,
        0,
        0,
        gave_up_at=0,
        next_attempt_at=1300,
    )
    await registry.put(entry)
    http = MagicMock()
    http.get = AsyncMock(
        side_effect=[
            response(
                200,
                {
                    "success": True,
                    "data": [
                        {
                            "changed_by": "petrosa-cio:inside_bar_breakout",
                            "changed_at": datetime.fromtimestamp(0, UTC).isoformat(),
                        }
                    ],
                },
            ),
            response(
                200,
                {"success": True, "data": {"enabled_strategies": []}},
            ),
        ]
    )
    http.request = AsyncMock(return_value=response(200, {"success": True}))
    loop = build_loop(clock, cache, registry, http=http)

    await loop.tick()
    assert http.request.await_count == 0
    clock.now = 1301
    await loop.tick()
    assert http.request.await_count == 0
    assert (await registry.get("inside_bar_breakout")).status == "gave_up"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config_response",
    [
        response(500, {}),
        response(200, {"success": True, "data": {"enabled_strategies": "bad"}}),
        response(200, {"success": True, "data": None}),
    ],
)
async def test_ta_resume_config_failures_backoff(config_response):
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    await registry.put(PauseEntry("doji", "ta-bot", "paused", 0, 0, 0))
    http = MagicMock()
    http.get = AsyncMock(
        side_effect=[
            response(
                200,
                {
                    "success": True,
                    "data": [
                        {
                            "changed_by": "petrosa-cio:doji",
                            "changed_at": datetime.fromtimestamp(0, UTC).isoformat(),
                        }
                    ],
                },
            ),
            config_response,
        ]
    )
    http.request = AsyncMock()
    loop = build_loop(clock, cache, registry, http=http)

    await loop.tick()

    saved = await registry.get("doji")
    assert saved is not None and saved.attempts == 1
    http.request.assert_not_awaited()


@pytest.mark.asyncio
async def test_record_pause_refreshes_legacy_paused_entry_expiry():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    await registry.put(PauseEntry("doji", "ta-bot", "paused", 0, 0, 1800))

    entry = await registry.record_pause("doji", "ta-bot")

    assert entry is not None
    assert entry.expires_at == 2800
    assert entry.next_recheck_at == 2800


@pytest.mark.asyncio
async def test_instrument_llm_health_is_idempotent():
    clock = FakeClock()
    tracker = LLMHealthTracker(clock=clock)

    class Client:
        async def complete(self, prompt_id, system_prompt, user_context):
            return raw_response()

    client = Client()
    instrument_llm_health(client, tracker)
    instrument_llm_health(client, tracker)

    await client.complete("p", "s", {})
    assert tracker.sample_count() == 1


@pytest.mark.asyncio
async def test_resume_happy_path_and_foreign_change_guard():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    await registry.record_pause("doji", "ta-bot")
    clock.now += 1801
    tracker = healthy_tracker(clock)
    http = MagicMock()
    http.get = AsyncMock(
        return_value=response(
            200,
            {
                "success": True,
                "data": [
                    app_audit_item(
                        "doji",
                        "petrosa-cio:doji",
                        datetime.fromtimestamp(1000, UTC).isoformat(),
                    )
                ],
            },
        )
    )
    http.request = AsyncMock(return_value=response(200, {"success": True}))
    loop = AutoResumeLoop(
        registry,
        tracker,
        MagicMock(),
        http,
        {"ta-bot": "http://ta-bot"},
        cache,
        AsyncMock(),
        clock=clock,
    )

    await loop.tick()
    entry = await registry.get("doji")
    assert entry is not None and entry.status == "resumed"
    assert http.request.await_count == 1

    entry.status = "paused"
    entry.paused_at = clock.now
    entry.last_unavailable_at = clock.now
    entry.resumed_at = None
    await registry.put(entry)
    clock.now += 1801
    cache.values.pop("cio:auto_resume:lock:doji", None)
    for _ in range(10):
        tracker.record(True)
    http.get.return_value = response(
        200,
        {
            "success": True,
            "data": [
                app_audit_item(
                    "doji",
                    "operator",
                    datetime.fromtimestamp(clock.now, UTC).isoformat(),
                    removed=False,
                ),
                app_audit_item(
                    "doji",
                    "petrosa-cio:doji",
                    datetime.fromtimestamp(entry.paused_at, UTC).isoformat(),
                ),
            ],
        },
    )
    await loop.tick()
    assert await registry.get("doji") is None


@pytest.mark.asyncio
async def test_probe_runs_only_for_insufficient_health_samples():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    entry = PauseEntry("doji", "ta-bot", "paused", 0, 0, 0)
    await registry.put(entry)
    llm = MagicMock()
    llm.complete = AsyncMock(return_value=raw_response())
    loop = AutoResumeLoop(
        registry,
        LLMHealthTracker(clock=clock),
        llm,
        MagicMock(),
        {"ta-bot": "http://ta-bot"},
        cache,
        AsyncMock(),
        clock=clock,
    )

    await loop.tick()
    llm.complete.assert_awaited_once_with(
        HEALTH_PROBE_PROMPT_ID,
        HEALTH_PROBE_SYSTEM_PROMPT,
        {"probe": "cio_auto_resume"},
    )


def build_loop(clock, cache, registry, http=None, tracker=None, nats=None):
    return AutoResumeLoop(
        registry,
        tracker or healthy_tracker(clock),
        MagicMock(),
        http or MagicMock(),
        {"ta-bot": "http://ta-bot"},
        cache,
        nats or AsyncMock(),
        interval_seconds=0.01,
        clock=clock,
    )


@pytest.mark.asyncio
async def test_loop_survives_tick_errors_and_stops():
    clock = FakeClock()
    loop = build_loop(clock, FakeCache(), LLMPauseRegistry(FakeCache(), clock=clock))
    loop.tick = AsyncMock(side_effect=[RuntimeError("tick"), None])
    await loop.start()
    await asyncio.sleep(0.05)
    await loop.stop()
    assert loop.tick.await_count >= 2


@pytest.mark.asyncio
async def test_tick_cleans_old_entries_and_gives_up_flapping():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    stable = PauseEntry("stable", "ta-bot", "resumed", 0, 0, 1800, resumed_at=-4000)
    expired = PauseEntry("expired", "ta-bot", "gave_up", 0, 0, 1800, gave_up_at=-90000)
    flapping = PauseEntry(
        "flapping", "ta-bot", "paused", 0, 0, 1800, flap_count=MAX_FLAPS
    )
    await registry.put(stable)
    await registry.put(expired)
    await registry.put(flapping)
    nats = AsyncMock()
    loop = build_loop(clock, cache, registry, nats=nats)
    await loop.tick()
    assert await registry.get("stable") is None
    assert await registry.get("expired") is None
    assert (await registry.get("flapping")).status == "gave_up"
    nats.publish.assert_awaited_once()


@pytest.mark.asyncio
async def test_resume_precheck_and_request_failures_backoff_and_alert():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    entry = PauseEntry("doji", "ta-bot", "paused", 0, 0, 0, attempts=MAX_ATTEMPTS - 1)
    await registry.put(entry)
    audit = response(
        200,
        {
            "success": True,
            "data": [
                app_audit_item(
                    "doji",
                    "petrosa-cio:doji",
                    datetime.fromtimestamp(0, UTC).isoformat(),
                )
            ],
        },
    )
    http = MagicMock(get=AsyncMock(return_value=audit))
    http.request = AsyncMock(return_value=response(500, {"success": False}))
    nats = AsyncMock()
    loop = build_loop(clock, cache, registry, http=http, nats=nats)
    await loop.tick()
    saved = await registry.get("doji")
    assert saved is not None and saved.status == "gave_up"
    assert saved.gave_up_reason == "failed_attempts"
    nats.publish.assert_awaited_once()


@pytest.mark.asyncio
async def test_failure_backoff_is_bounded_and_gave_up_survives_reload():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    entry = PauseEntry("doji", "ta-bot", "paused", 0, 0, 0, attempts=1000)
    await registry.put(entry)
    nats = AsyncMock()
    loop = build_loop(clock, cache, registry, nats=nats)

    await loop._record_failure(entry, "ta-bot audit data missing a non-empty list")

    saved = await registry.get("doji")
    assert saved is not None
    assert saved.status == "gave_up"
    assert saved.next_attempt_at - clock() == MAX_PAUSE_SECONDS
    nats.publish.assert_awaited_once()

    reloaded = LLMPauseRegistry(cache, clock=clock)
    request = AsyncMock()
    resumed = build_loop(clock, cache, reloaded, http=MagicMock(request=request))
    await resumed.tick()
    assert (await reloaded.get("doji")).status == "gave_up"
    request.assert_not_awaited()


@pytest.mark.asyncio
async def test_resume_429_defers_without_attempt_and_body_failure_counts():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    entry = PauseEntry("doji", "ta-bot", "paused", 0, 0, 0)
    await registry.put(entry)
    audit = response(
        200,
        {
            "success": True,
            "data": [
                app_audit_item(
                    "doji",
                    "petrosa-cio:doji",
                    datetime.fromtimestamp(0, UTC).isoformat(),
                )
            ],
        },
    )
    http = MagicMock(get=AsyncMock(return_value=audit))
    http.request = AsyncMock(return_value=response(429, {"retry_after": 5}))
    loop = build_loop(clock, cache, registry, http=http)
    await loop.tick()
    saved = await registry.get("doji")
    assert saved is not None and saved.attempts == 0 and saved.next_attempt_at == 1060

    cache.values.pop("cio:auto_resume:lock:doji", None)
    saved.next_attempt_at = 0
    await registry.put(saved)
    http.request.return_value = response(
        200, {"success": False, "error": {"code": "bad"}}
    )
    await loop.tick()
    saved = await registry.get("doji")
    assert saved is not None and saved.attempts == 1


@pytest.mark.asyncio
async def test_resume_gates_freeze_lock_and_unroutable():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    entry = PauseEntry("doji", "missing", "paused", 0, 0, 0)
    await registry.put(entry)
    loop = AutoResumeLoop(
        registry,
        healthy_tracker(clock),
        MagicMock(),
        MagicMock(),
        {},
        cache,
        AsyncMock(),
        clock=clock,
    )
    await loop.tick()
    assert (await registry.get("doji")).status == "gave_up"

    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    entry = PauseEntry("doji", "ta-bot", "paused", 0, 0, 0)
    await registry.put(entry)
    cache.values["cio:freeze:doji"] = "LOCKED"
    http = MagicMock(request=AsyncMock())
    loop = build_loop(clock, cache, registry, http=http)
    await loop.tick()
    http.request.assert_not_awaited()

    cache.values.pop("cio:freeze:doji", None)
    cache.values["cio:auto_resume:lock:doji"] = "1"
    await loop.tick()
    http.request.assert_not_awaited()

    cache.values.pop("cio:auto_resume:lock:doji", None)
    registry.get = AsyncMock(return_value=None)
    await loop.tick()
    http.request.assert_not_awaited()


@pytest.mark.asyncio
async def test_resume_precheck_rejects_malformed_audit_data(caplog):
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    await registry.put(PauseEntry("doji", "ta-bot", "paused", 0, 0, 0))
    http = MagicMock(
        get=AsyncMock(return_value=response(200, {"success": True, "data": [{}]}))
    )
    loop = build_loop(clock, cache, registry, http=http)
    await loop.tick()
    assert (await registry.get("doji")).attempts == 1
    assert "service=ta-bot" in caplog.text
    # petrosa-cio#437: a record without configs is no evidence of CIO's removal
    assert "ta-bot application audit has no CIO removal of doji" in caplog.text

    cache.values.pop("cio:auto_resume:lock:doji", None)
    entry = await registry.get("doji")
    entry.attempts = 0
    entry.next_attempt_at = 0
    await registry.put(entry)
    http.get.return_value = response(500, {})
    await loop.tick()
    assert (await registry.get("doji")).attempts == 1


@pytest.mark.asyncio
async def test_failure_persists_terminal_state_without_intermediate_paused_write():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    entry = PauseEntry("doji", "ta-bot", "paused", 0, 0, 0, attempts=MAX_ATTEMPTS - 1)
    writes = []
    original_put = registry.put

    async def record_write(value):
        writes.append(value.status)
        return await original_put(value)

    registry.put = record_write
    loop = build_loop(clock, cache, registry)
    await loop._record_failure(entry, "ta-bot audit response missing fields: data")

    assert writes == ["gave_up"]
    assert (await registry.get("doji")).status == "gave_up"


@pytest.mark.asyncio
async def test_resume_precheck_reports_realtime_state_evidence():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    missing_data = PauseEntry("missing-data", "realtime-strategies", "paused", 0, 0, 0)
    bad_state = PauseEntry("bad-state", "realtime-strategies", "paused", 0, 0, 0)
    await registry.put(missing_data)
    await registry.put(bad_state)
    http = MagicMock(
        get=AsyncMock(
            side_effect=[
                response(200, {"success": True}),
                response(200, {"success": True, "data": {"state": "running"}}),
            ]
        )
    )
    loop = build_loop(clock, cache, registry, http=http)
    loop.service_urls["realtime-strategies"] = "http://realtime-strategies"

    await loop._resume_one(missing_data)
    await loop._resume_one(bad_state)

    assert (await registry.get("missing-data")).attempts == 1
    assert (await registry.get("bad-state")).attempts == 1


@pytest.mark.asyncio
async def test_resume_precheck_reports_non_verifiable_response_fields():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    entries = [
        PauseEntry("not-object", "ta-bot", "paused", 0, 0, 0),
        PauseEntry("not-success", "ta-bot", "paused", 0, 0, 0),
        PauseEntry("not-state", "realtime-strategies", "paused", 0, 0, 0),
        PauseEntry("not-owner", "realtime-strategies", "paused", 0, 0, 0),
    ]
    for entry in entries:
        await registry.put(entry)
    http = MagicMock(
        get=AsyncMock(
            side_effect=[
                response(200, []),
                response(200, {"success": False, "data": []}),
                response(200, {"success": True, "data": []}),
                response(
                    200,
                    {
                        "success": True,
                        "data": {"state": "paused", "changed_by": "other"},
                    },
                ),
            ]
        )
    )
    loop = build_loop(clock, cache, registry, http=http)
    loop.service_urls["realtime-strategies"] = "http://realtime-strategies"

    for entry in entries:
        await loop._resume_one(entry)

    for entry in entries:
        assert (await registry.get(entry.strategy_id)).attempts == 1


@pytest.mark.asyncio
async def test_loop_start_is_idempotent_and_empty_tick_is_noop():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    loop = build_loop(clock, cache, registry)
    await loop.tick()
    await loop.start()
    task = loop._task
    await loop.start()
    assert loop._task is task
    await loop.stop()


@pytest.mark.asyncio
async def test_tick_attempt_limit_probe_failure_lock_and_max_resumes():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    limited = PauseEntry("limited", "ta-bot", "paused", 0, 0, 0, attempts=MAX_ATTEMPTS)
    await registry.put(limited)
    loop = build_loop(clock, cache, registry)
    await loop.tick()
    assert (await registry.get("limited")).status == "gave_up"

    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    await registry.put(PauseEntry("probe", "ta-bot", "paused", 0, 0, 0))
    llm = MagicMock(complete=AsyncMock(side_effect=RuntimeError("down")))
    loop = AutoResumeLoop(
        registry,
        LLMHealthTracker(clock=clock),
        llm,
        MagicMock(),
        {"ta-bot": "http://ta-bot"},
        cache,
        AsyncMock(),
        clock=clock,
    )
    await loop.tick()
    assert llm.complete.await_count == 1

    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    for index in range(4):
        await registry.put(PauseEntry(f"s{index}", "ta-bot", "paused", 0, 0, 0))
    http = MagicMock()
    http.get = AsyncMock(
        return_value=response(
            200,
            {
                "success": True,
                "data": [
                    app_audit_item(
                        f"s{index}",
                        f"petrosa-cio:s{index}",
                        datetime.fromtimestamp(0, UTC).isoformat(),
                    )
                    for index in range(4)
                ],
            },
        )
    )
    http.request = AsyncMock(return_value=response(200, {"success": True}))
    loop = build_loop(clock, cache, registry, http=http)
    await loop.tick()
    assert http.request.await_count == 3
    # Redis key family cio:auto_resume:lock:* is ephemeral: 120s TTL (docs/REDIS_KEYS.md).
    assert cache.lock_ttls
    assert all(
        key.startswith("cio:auto_resume:lock:") and ttl == 120
        for key, ttl in cache.lock_ttls.items()
    )


@pytest.mark.asyncio
async def test_resume_audit_edges_and_foreign_change():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    http = MagicMock()
    loop = build_loop(clock, cache, registry, http=http)

    cases = [
        {"success": True, "data": []},
        {"success": True, "data": [1]},
        {"success": True, "data": [{}]},
        {"success": True, "data": [{"changed_at": "bad", "changed_by": "x"}]},
        {
            "success": True,
            "data": [{"changed_at": "1970-01-01T00:00:00", "changed_by": 1}],
        },
    ]
    for index, body in enumerate(cases):
        entry = PauseEntry(f"bad{index}", "ta-bot", "paused", 0, 0, 0)
        await registry.put(entry)
        http.get = AsyncMock(return_value=response(200, body))
        await loop._resume_one(entry)
        assert (await registry.get(entry.strategy_id)).attempts == 1

    entry = PauseEntry("foreign", "ta-bot", "paused", 0, 0, 0)
    await registry.put(entry)
    http.get = AsyncMock(
        return_value=response(
            200,
            {
                "success": True,
                "data": [  # an operator re-enabled it after CIO's pause
                    app_audit_item(
                        "foreign",
                        "operator",
                        "1970-01-01T00:01:00+00:00",
                        removed=False,
                    ),
                    app_audit_item(
                        "foreign", "petrosa-cio:foreign", "1970-01-01T00:00:00+00:00"
                    ),
                ],
            },
        )
    )
    await loop._resume_one(entry)
    assert await registry.get("foreign") is None

    entry = PauseEntry("window", "ta-bot", "paused", 0, 0, 0)
    await registry.put(entry)
    http.get = AsyncMock(
        return_value=response(
            200,
            {
                "success": True,
                "data": [
                    app_audit_item(
                        "window",
                        "petrosa-cio:window",
                        datetime.fromtimestamp(1, UTC).isoformat(),
                    )
                ]
                * 20,
            },
        )
    )
    await loop._resume_one(entry)
    assert (await registry.get("window")).attempts == 1


@pytest.mark.asyncio
async def test_resume_request_exception_and_429_default():
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    entry = PauseEntry("doji", "ta-bot", "paused", 0, 0, 0)
    await registry.put(entry)
    audit = response(
        200,
        {
            "success": True,
            "data": [
                {
                    "changed_by": "petrosa-cio:owner",
                    "changed_at": datetime.fromtimestamp(0, UTC).isoformat(),
                }
            ],
        },
    )
    http = MagicMock(get=AsyncMock(return_value=audit))
    http.request = AsyncMock(side_effect=RuntimeError("down"))
    loop = build_loop(clock, cache, registry, http=http)
    await loop._resume_one(entry)
    assert (await registry.get("doji")).attempts == 1

    entry.attempts = 0
    entry.next_attempt_at = 0
    await registry.put(entry)
    cache.values.pop("cio:auto_resume:lock:doji", None)
    http.request = AsyncMock(return_value=response(429, {}))
    await loop._resume_one(entry)
    assert (await registry.get("doji")).next_attempt_at == 1300


@pytest.mark.asyncio
async def test_realtime_pause_ended_upstream_is_recorded_as_resumed_not_failed():
    """petrosa-cio#420: realtime-strategies ended the pause -> resumed (flap tracking kept), no failure."""
    clock = FakeClock(datetime(2026, 11, 24, 17, 0, tzinfo=UTC).timestamp())
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    paused_at = datetime(2026, 11, 24, 15, 23, 26, tzinfo=UTC).timestamp()
    expired = PauseEntry("expired", "realtime-strategies", "paused", paused_at, 0, 0)
    no_time = PauseEntry("no-time", "realtime-strategies", "paused", paused_at, 0, 0)
    earlier = PauseEntry("earlier", "realtime-strategies", "paused", paused_at, 0, 0)
    bad_time = PauseEntry("bad-time", "realtime-strategies", "paused", paused_at, 0, 0)
    for entry in (expired, no_time, earlier, bad_time):
        await registry.put(entry)

    def running(changed_at):
        data = {"state": "running", "changed_by": "realtime-strategies:expiry"}
        if changed_at is not None:
            data["changed_at"] = changed_at
        return response(200, {"success": True, "data": data})

    http = MagicMock(
        get=AsyncMock(
            side_effect=[
                running("2026-11-24T15:53:22.406848+00:00"),
                running(None),
                running("2026-11-24T15:00:00"),
                running("not-a-time"),
            ]
        ),
        request=AsyncMock(),
    )
    loop = build_loop(clock, cache, registry, http=http)
    loop.service_urls["realtime-strategies"] = "http://realtime-strategies"

    for entry in (expired, no_time, earlier, bad_time):
        await loop._resume_one(entry)

    ended = await registry.get("expired")
    assert ended.status == "resumed"
    # The upstream end time, not when CIO noticed (FakeClock is later).
    assert ended.resumed_at == min(
        clock.now,
        datetime.fromisoformat("2026-11-24T15:53:22.406848+00:00").timestamp(),
    )
    assert ended.attempts == 0
    http.request.assert_not_awaited()
    for strategy_id in ("no-time", "earlier", "bad-time"):
        assert (await registry.get(strategy_id)).attempts == 1


@pytest.mark.asyncio
async def test_realtime_pause_ended_upstream_keeps_flap_escalation():
    """petrosa-cio#420 review: a re-pause after an upstream end must still count as a flap."""
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    await registry.record_pause("iceberg_detector", "realtime-strategies")
    entry = await registry.get("iceberg_detector")
    changed_at = datetime.fromtimestamp(entry.paused_at + 1800, UTC).isoformat()
    clock.now = entry.paused_at + 2400
    http = MagicMock(
        get=AsyncMock(
            return_value=response(
                200,
                {
                    "success": True,
                    "data": {
                        "state": "running",
                        "changed_by": "petrosa-cio:lifecycle:iceberg_detector",
                        "changed_at": changed_at,
                    },
                },
            )
        ),
        request=AsyncMock(),
    )
    loop = build_loop(clock, cache, registry, http=http)
    loop.service_urls["realtime-strategies"] = "http://realtime-strategies"

    await loop._resume_one(entry)
    clock.now += 60
    await registry.record_pause("iceberg_detector", "realtime-strategies")

    again = await registry.get("iceberg_detector")
    assert again.flap_count == 1
    assert again.min_pause_seconds == 3600


def _published(nats: AsyncMock, event: str) -> list[dict]:
    import json

    return [
        json.loads(call.args[1])
        for call in nats.publish.await_args_list
        if call.args[0].startswith(f"cio.lifecycle.pause.{event}.")
    ]


@pytest.mark.asyncio
async def test_realtime_renewal_extends_the_upstream_pause_422():
    """petrosa-cio#422: a renewal moves realtime-strategies' own expiry, not only CIO's registry."""
    clock = FakeClock(datetime(2026, 11, 26, 12, 0, tzinfo=UTC).timestamp())
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    await registry.put(
        PauseEntry(
            "iceberg_detector",
            "realtime-strategies",
            "paused",
            clock.now - 7200,
            clock.now - 7200,
            3600,
            expires_at=clock.now - 3600,
            guarded_evidence={"ingest": {"verdict": "unhealthy"}},
        )
    )
    subscriber = MagicMock()
    subscriber.pause_evidence.return_value = {"ingest": {"verdict": "unhealthy"}}
    http = MagicMock(put=AsyncMock(return_value=response(200, {"success": True})))
    loop = AutoResumeLoop(
        registry,
        healthy_tracker(clock),
        MagicMock(),
        http,
        {"realtime-strategies": "http://strategies"},
        cache,
        AsyncMock(),
        evaluator_subscriber=subscriber,
        clock=clock,
    )

    await loop.tick()

    saved = await registry.get("iceberg_detector")
    assert saved.renewal_count == 1
    assert saved.expires_at == clock.now + 3600  # the entry's own min_pause, not 1800
    http.put.assert_awaited_once()
    url = http.put.await_args.args[0]
    payload = http.put.await_args.kwargs["json"]
    assert url == "http://strategies/api/v1/strategies/iceberg_detector/state"
    assert payload["state"] == "paused"
    # CIO's expiry plus the backstop, so CIO's own recheck runs before the upstream end.
    assert payload["expires_at"] == saved.expires_at + UPSTREAM_BACKSTOP_SECONDS
    assert payload["changed_by"] == "petrosa-cio:lifecycle:iceberg_detector"
    assert saved.paused_at == clock.now


@pytest.mark.asyncio
async def test_failed_realtime_renewal_keeps_the_old_paused_at_422():
    """Review of #429: the upstream pause still ends at its old expiry, so that end must still be
    recognised (changed_at after paused_at) instead of failing the precheck three times."""
    clock = FakeClock(datetime(2026, 11, 26, 12, 0, tzinfo=UTC).timestamp())
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    old_paused_at = clock.now - 3700
    await registry.put(
        PauseEntry(
            "iceberg_detector",
            "realtime-strategies",
            "paused",
            old_paused_at,
            old_paused_at,
            3600,
            expires_at=clock.now - 100,
            guarded_evidence={"ingest": {"verdict": "unhealthy"}},
        )
    )
    subscriber = MagicMock()
    subscriber.pause_evidence.return_value = {"ingest": {"verdict": "unhealthy"}}
    http = MagicMock(put=AsyncMock(side_effect=TimeoutError()))
    loop = AutoResumeLoop(
        registry,
        healthy_tracker(clock),
        MagicMock(),
        http,
        {"realtime-strategies": "http://strategies"},
        cache,
        AsyncMock(),
        evaluator_subscriber=subscriber,
        clock=clock,
    )

    await loop.tick()

    saved = await registry.get("iceberg_detector")
    assert saved.renewal_count == 1
    assert saved.paused_at == old_paused_at
    # A pause sent before the backstop existed ended upstream at CIO's own expiry, before the
    # renewal; with paused_at moved to the renewal time that end would read as "not ended".
    upstream_end = datetime.fromtimestamp(clock.now - 100, UTC).isoformat()
    assert not loop._changed_after_pause(upstream_end, clock.now)
    assert loop._changed_after_pause(upstream_end, saved.paused_at)


@pytest.mark.asyncio
async def test_realtime_renewal_upstream_failure_is_logged_not_raised_422(caplog):
    clock = FakeClock(datetime(2026, 11, 26, 12, 0, tzinfo=UTC).timestamp())
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    entry = PauseEntry(
        "iceberg_detector", "realtime-strategies", "paused", 0, 0, 1800, expires_at=0
    )
    http = MagicMock(put=AsyncMock(return_value=response(503, {"success": False})))
    loop = build_loop(clock, cache, registry, http=http)
    loop.service_urls["realtime-strategies"] = "http://strategies"

    assert await loop._extend_upstream_pause(entry) is False
    http.put = AsyncMock(side_effect=TimeoutError())
    assert await loop._extend_upstream_pause(entry) is False
    loop.service_urls.pop("realtime-strategies")
    assert await loop._extend_upstream_pause(entry) is False
    failures = [
        r.getMessage()
        for r in caplog.records
        if "AUTO_RESUME_UPSTREAM_EXTEND_FAILED" in r.getMessage()
    ]
    assert [f.rsplit("detail=", 1)[1] for f in failures] == [
        "status=503",
        "exc_type=TimeoutError",
        "unroutable",
    ]


@pytest.mark.asyncio
async def test_realtime_flapping_give_up_does_not_claim_left_paused_422(caplog):
    """A realtime pause ends upstream at its expiry, so the give-up must not say "left paused"."""
    clock = FakeClock(datetime(2026, 11, 26, 12, 0, tzinfo=UTC).timestamp())
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    await registry.put(
        PauseEntry(
            "iceberg_detector",
            "realtime-strategies",
            "paused",
            clock.now,
            clock.now,
            14400,
            flap_count=MAX_FLAPS,
            expires_at=clock.now + 14400,
        )
    )
    await registry.put(
        PauseEntry("ta_strategy", "ta-bot", "paused", 0, 0, 1800, flap_count=MAX_FLAPS)
    )
    nats = AsyncMock()
    loop = build_loop(clock, cache, registry, nats=nats)

    await loop.tick()

    gave_up = {
        r.getMessage().split()[1]: r.getMessage()
        for r in caplog.records
        if r.getMessage().startswith("AUTO_RESUME_GAVE_UP")
    }
    realtime = gave_up["strategy_id=iceberg_detector"]
    assert "left paused" not in realtime
    assert "re-enable manually" not in realtime
    assert "2026-11-26T16:30:00+00:00" in realtime  # CIO expiry + backstop
    assert "not re-verified" in realtime
    assert "left paused, re-enable manually" in gave_up["strategy_id=ta_strategy"]
    assert (await registry.get("iceberg_detector")).status == "gave_up"


@pytest.mark.asyncio
async def test_resumed_event_says_who_ended_the_pause_422():
    clock = FakeClock(datetime(2026, 11, 26, 12, 0, tzinfo=UTC).timestamp())
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    paused_at = clock.now - 3600
    upstream = PauseEntry("upstream", "realtime-strategies", "paused", paused_at, 0, 0)
    await registry.put(upstream)
    changed_at = datetime.fromtimestamp(paused_at + 1800, UTC).isoformat()
    http = MagicMock(
        get=AsyncMock(
            return_value=response(
                200,
                {
                    "success": True,
                    "data": {
                        "state": "running",
                        "changed_by": "realtime-strategies:expiry",
                        "changed_at": changed_at,
                    },
                },
            )
        ),
        request=AsyncMock(),
    )
    nats = AsyncMock()
    loop = build_loop(clock, cache, registry, http=http, nats=nats)
    loop.service_urls["realtime-strategies"] = "http://realtime-strategies"

    await loop._resume_one(upstream)

    [event] = _published(nats, "resumed")
    assert event["changed_by"] == "realtime-strategies:expiry"
    assert event["changed_at"] == changed_at


@pytest.mark.asyncio
async def test_cio_resume_event_names_the_writer_cio_sent_422():
    clock = FakeClock(datetime(2026, 11, 26, 12, 0, tzinfo=UTC).timestamp())
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    paused_at = clock.now - 3600
    entry = PauseEntry(
        "iceberg_detector", "realtime-strategies", "paused", paused_at, 0, 0
    )
    await registry.put(entry)
    http = MagicMock(
        get=AsyncMock(
            return_value=response(
                200,
                {
                    "success": True,
                    "data": {
                        "state": "paused",
                        "changed_by": "petrosa-cio:lifecycle:iceberg_detector",
                        "changed_at": datetime.fromtimestamp(
                            paused_at, UTC
                        ).isoformat(),
                    },
                },
            )
        ),
        request=AsyncMock(return_value=response(200, {"success": True})),
    )
    nats = AsyncMock()
    loop = build_loop(clock, cache, registry, http=http, nats=nats)
    loop.service_urls["realtime-strategies"] = "http://realtime-strategies"

    await loop._resume_one(entry)

    [event] = _published(nats, "resumed")
    assert event["changed_by"] == "petrosa-cio:lifecycle:iceberg_detector"
    assert event["changed_at"] == datetime.fromtimestamp(clock.now, UTC).isoformat()


@pytest.mark.asyncio
async def test_a_policy_pause_keeps_the_flap_history_of_a_resumed_strategy_433():
    """petrosa-cio#433: resume, LLM policy pause, re-pause within the window counts as a flap."""
    clock = FakeClock()
    registry = LLMPauseRegistry(FakeCache(), clock=clock)
    await registry.record_pause("iceberg_detector", "realtime-strategies")
    entry = await registry.get("iceberg_detector")
    clock.now += 1900
    entry.status = "resumed"
    entry.resumed_at = clock.now
    await registry.put(entry)

    clock.now += 120  # production: resume 05:33, policy pause, re-pause 05:35
    await registry.remove("iceberg_detector", "non_llm_pause action=pause_strategy")
    await registry.record_pause("iceberg_detector", "realtime-strategies")

    entry = await registry.get("iceberg_detector")
    assert entry is not None
    assert entry.status == "paused"
    assert entry.flap_count == 1
    assert entry.min_pause_seconds == auto_resume_module.MIN_PAUSE_SECONDS * 2
    assert entry.expires_at == clock.now + auto_resume_module.MIN_PAUSE_SECONDS * 2


@pytest.mark.asyncio
async def test_other_removals_still_delete_the_entry_433():
    clock = FakeClock()
    registry = LLMPauseRegistry(FakeCache(), clock=clock)
    await registry.record_pause("paused_one", "realtime-strategies")
    await registry.remove("paused_one", "non_llm_pause action=fail_safe")
    assert await registry.get("paused_one") is None  # an active pause is superseded

    await registry.record_pause("resumed_one", "realtime-strategies")
    entry = await registry.get("resumed_one")
    entry.status = "resumed"
    entry.resumed_at = clock.now
    await registry.put(entry)
    await registry.remove("resumed_one", "stable")
    assert await registry.get("resumed_one") is None  # tick's cleanup still works


@pytest.mark.asyncio
async def test_a_policy_pause_keeps_an_escalated_pause_433():
    """Review of #434: a policy pause during a flapped pause keeps its escalation and expiry."""
    clock = FakeClock()
    registry = LLMPauseRegistry(FakeCache(), clock=clock)
    await registry.record_pause("iceberg_detector", "realtime-strategies")
    entry = await registry.get("iceberg_detector")
    entry.status = "resumed"
    entry.resumed_at = clock.now + 1900
    clock.now += 2000
    await registry.put(entry)
    await registry.record_pause("iceberg_detector", "realtime-strategies")
    escalated = await registry.get("iceberg_detector")
    assert escalated.flap_count == 1

    clock.now += 120  # a second policy pause while the escalated pause is in force
    await registry.remove("iceberg_detector", "non_llm_pause action=pause_strategy")
    await registry.record_pause("iceberg_detector", "realtime-strategies", restart=True)

    entry = await registry.get("iceberg_detector")
    assert entry.status == "paused"
    assert entry.flap_count == 1
    assert entry.min_pause_seconds == escalated.min_pause_seconds
    assert (
        entry.expires_at == clock.now + escalated.min_pause_seconds
    )  # restarted, not cut
    assert entry.expires_at > escalated.expires_at


@pytest.mark.asyncio
async def test_a_policy_pause_on_an_expired_escalated_pause_restarts_it_433():
    """Review of #434: a kept escalated pause whose expiry passed restarts at the policy pause."""
    clock = FakeClock()
    registry = LLMPauseRegistry(FakeCache(), clock=clock)
    await registry.record_pause("iceberg_detector", "realtime-strategies")
    entry = await registry.get("iceberg_detector")
    entry.status = "resumed"
    entry.resumed_at = clock.now + 1900
    clock.now += 2000
    await registry.put(entry)
    await registry.record_pause("iceberg_detector", "realtime-strategies")
    escalated = await registry.get("iceberg_detector")
    escalated.attempts = 3
    escalated.next_attempt_at = clock.now + 99
    await registry.put(escalated)

    clock.now = escalated.expires_at + 100  # the escalated expiry has passed
    await registry.remove("iceberg_detector", "non_llm_pause action=pause_strategy")
    untouched = await registry.get("iceberg_detector")  # the PUT has not succeeded yet
    assert untouched.paused_at == escalated.paused_at
    assert untouched.attempts == 3
    await registry.record_pause("iceberg_detector", "realtime-strategies", restart=True)

    entry = await registry.get("iceberg_detector")
    assert entry.status == "paused" and entry.flap_count == 1
    assert entry.paused_at == clock.now
    assert entry.expires_at == clock.now + entry.min_pause_seconds
    assert entry.next_recheck_at == entry.expires_at
    assert entry.attempts == 0 and entry.next_attempt_at == 0.0


@pytest.mark.asyncio
async def test_a_policy_pause_still_clears_a_gave_up_entry_433():
    """Review of #434: only resumed and flapped paused entries are kept, as on main otherwise."""
    clock = FakeClock()
    registry = LLMPauseRegistry(FakeCache(), clock=clock)
    await registry.record_pause("iceberg_detector", "realtime-strategies")
    entry = await registry.get("iceberg_detector")
    entry.status = "gave_up"
    entry.flap_count = 3
    entry.gave_up_at = clock.now
    await registry.put(entry)
    await registry.remove("iceberg_detector", "non_llm_pause action=pause_strategy")
    assert await registry.get("iceberg_detector") is None


@pytest.mark.asyncio
async def test_an_unavailable_re_touch_does_not_restart_a_pause_433():
    clock = FakeClock()
    registry = LLMPauseRegistry(FakeCache(), clock=clock)
    first = await registry.record_pause("iceberg_detector", "realtime-strategies")
    clock.now += 600
    again = await registry.record_pause("iceberg_detector", "realtime-strategies")
    assert again.paused_at == first.paused_at
    assert again.expires_at == first.expires_at


@pytest.mark.asyncio
async def test_a_fail_safe_still_clears_a_flapped_pause_433():
    """Review of #434: a fail-safe pause has no expiry, so CIO must never auto-resume it."""
    clock = FakeClock()
    registry = LLMPauseRegistry(FakeCache(), clock=clock)
    await registry.record_pause("iceberg_detector", "realtime-strategies")
    entry = await registry.get("iceberg_detector")
    entry.flap_count = 1
    await registry.put(entry)
    await registry.remove("iceberg_detector", "non_llm_pause action=fail_safe")
    assert await registry.get("iceberg_detector") is None


def test_the_router_removes_with_the_policy_pause_reason_433():
    import inspect

    import cio.core.router as router_module

    source = " ".join(inspect.getsource(router_module.OutputRouter).split())
    assert "remove( strategy_id, POLICY_PAUSE_REASON )" in source
    assert (
        auto_resume_module.POLICY_PAUSE_REASON == "non_llm_pause action=pause_strategy"
    )


@pytest.mark.asyncio
async def test_plan_pause_matches_record_pause_and_writes_nothing_435():
    """petrosa-cio#435: the planned entry is the recorded one; planning has no side effect."""
    for status, restart in (("resumed", False), ("paused", True), ("paused", False)):
        clock = FakeClock()
        cache = FakeCache()
        registry = LLMPauseRegistry(cache, clock=clock)
        await registry.record_pause("s", "realtime-strategies")
        entry = await registry.get("s")
        entry.status = status
        entry.flap_count = 1
        entry.resumed_at = clock.now if status == "resumed" else None
        entry.attempts = 2
        await registry.put(entry)
        clock.now += 300
        before = dict(cache.hashes)

        planned = await registry.plan_pause("s", "realtime-strategies", restart=restart)
        assert cache.hashes == before  # nothing written
        recorded = await registry.record_pause(
            "s", "realtime-strategies", restart=restart
        )

        assert planned.status == recorded.status
        assert planned.expires_at == recorded.expires_at
        assert planned.min_pause_seconds == recorded.min_pause_seconds
        assert planned.flap_count == recorded.flap_count


@pytest.mark.asyncio
async def test_plan_pause_plans_a_first_pause_when_the_store_fails_435():
    class Broken(FakeCache):
        async def hget(self, key, field):
            raise RuntimeError("down")

        async def get(self, key):
            raise RuntimeError("down")

    clock = FakeClock()
    registry = LLMPauseRegistry(Broken(), clock=clock)
    planned = await registry.plan_pause("s", "realtime-strategies")
    # an unreadable store plans a first pause: the same expiry the router sent before #435
    assert planned is not None and planned.flap_count == 0
    assert planned.expires_at == clock.now + auto_resume_module.MIN_PAUSE_SECONDS


@pytest.mark.asyncio
async def test_plan_pause_returns_none_on_an_unexpected_error_435(monkeypatch):
    registry = LLMPauseRegistry(FakeCache(), clock=FakeClock())

    def broken(*args, **kwargs):
        raise RuntimeError("bug")

    monkeypatch.setattr(registry, "_next_pause_entry", broken)
    assert await registry.plan_pause("s", "realtime-strategies") is None


@pytest.mark.asyncio
async def test_a_re_touched_pause_takes_new_guarded_evidence_435():
    registry = LLMPauseRegistry(FakeCache(), clock=FakeClock())
    await registry.record_pause("s", "realtime-strategies")
    entry = await registry.record_pause(
        "s",
        "realtime-strategies",
        guarded_evidence={"ingest": {"verdict": "unhealthy"}},
    )
    assert entry.guarded_evidence == {"ingest": {"verdict": "unhealthy"}}


@pytest.mark.asyncio
async def test_ta_bot_resume_reads_the_application_audit_437():
    """petrosa-cio#437: the pause is an application-config change, so prove it there.

    Production shape: other strategies' pauses and unrelated settings changes are in the same
    trail; ta-bot stamps CIO's removal before CIO records the pause (clock skew).
    """
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    await registry.record_pause("band_fade_reversal", "ta-bot")
    paused_at = (await registry.get("band_fade_reversal")).paused_at
    clock.now += 1801
    at = lambda ts: datetime.fromtimestamp(ts, UTC).isoformat()  # noqa: E731
    audit = {
        "success": True,
        "data": [
            {  # an unrelated setting an operator changed an hour before the pause
                "changed_by": "operator",
                "changed_at": at(paused_at - 3600),
                "old_config": {"enabled_strategies": ["other"], "min_confidence": 0.7},
                "new_config": {"enabled_strategies": ["other"], "min_confidence": 0.75},
            },
            app_audit_item("other", "petrosa-cio:other", at(paused_at + 100)),
            app_audit_item(
                "band_fade_reversal",
                "petrosa-cio:band_fade_reversal",
                at(paused_at - 60),
            ),
        ],
    }
    http = MagicMock()
    http.get = AsyncMock(
        side_effect=lambda url, **kwargs: response(
            200,
            audit
            if url.endswith("/config/application/audit")
            else {"success": True, "data": {"enabled_strategies": ["other"]}},
        )
    )
    http.request = AsyncMock(return_value=response(200, {"success": True}))
    loop = AutoResumeLoop(
        registry,
        healthy_tracker(clock),
        MagicMock(),
        http,
        {"ta-bot": "http://ta-bot"},
        cache,
        AsyncMock(),
        clock=clock,
    )

    await loop.tick()

    urls = [call.args[0] for call in http.get.await_args_list]
    assert "http://ta-bot/api/v1/config/application/audit" in urls
    assert not any("/strategies/band_fade_reversal/audit" in url for url in urls)
    entry = await registry.get("band_fade_reversal")
    assert entry is not None and entry.status == "resumed"


@pytest.mark.asyncio
async def test_ta_bot_resume_without_cio_removal_stays_unverifiable_437(caplog):
    clock = FakeClock()
    cache = FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    entry = PauseEntry("doji", "ta-bot", "paused", 1000, 1000, 0)
    await registry.put(entry)
    http = MagicMock()
    http.get = AsyncMock(
        return_value=response(
            200,
            {  # only an old removal, long before this pause
                "success": True,
                "data": [
                    app_audit_item(
                        "doji",
                        "petrosa-cio:doji",
                        datetime.fromtimestamp(100, UTC).isoformat(),
                    )
                ],
            },
        )
    )
    loop = build_loop(clock, cache, registry, http=http)
    await loop._resume_one(entry)
    assert (await registry.get("doji")).attempts == 1
    assert "ta-bot application audit has no CIO removal of doji" in caplog.text


def _tabot_loop(clock, cache, registry, data):
    http = MagicMock()
    http.get = AsyncMock(return_value=response(200, {"success": True, "data": data}))
    return build_loop(clock, cache, registry, http=http)


@pytest.mark.asyncio
async def test_ta_bot_operator_keeping_it_off_aborts_the_resume_437():
    """Review of #438: a foreign post that leaves the strategy disabled is a foreign change."""
    clock, cache = FakeClock(), FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    entry = PauseEntry("doji", "ta-bot", "paused", 1000, 1000, 0)
    await registry.put(entry)
    off = {"enabled_strategies": ["other"], "min_confidence": 0.7}
    loop = _tabot_loop(
        clock,
        cache,
        registry,
        [
            {
                "changed_by": "operator",
                "changed_at": datetime.fromtimestamp(1500, UTC).isoformat(),
                "old_config": off,
                "new_config": {**off, "min_confidence": 0.8},
            },
            app_audit_item(
                "doji", "petrosa-cio:doji", datetime.fromtimestamp(999, UTC).isoformat()
            ),
        ],
    )
    await loop._resume_one(entry)
    saved = await registry.get("doji")  # left to the operator, with a critical alert
    assert saved.status == "gave_up" and saved.gave_up_reason == "foreign_change"
    loop.nats_client.publish.assert_awaited()


@pytest.mark.asyncio
async def test_ta_bot_foreign_change_inside_the_skew_window_aborts_437():
    """Review of #438: the clock-skew allowance applies to foreign changes too."""
    clock, cache = FakeClock(), FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    entry = PauseEntry("doji", "ta-bot", "paused", 1000, 1000, 0)
    await registry.put(entry)
    loop = _tabot_loop(
        clock,
        cache,
        registry,
        [
            app_audit_item(  # stamped 30 s before CIO's paused_at by a slow clock
                "doji",
                "operator",
                datetime.fromtimestamp(970, UTC).isoformat(),
                removed=False,
            ),
            app_audit_item(
                "doji", "petrosa-cio:doji", datetime.fromtimestamp(960, UTC).isoformat()
            ),
        ],
    )
    await loop._resume_one(entry)
    assert await registry.get("doji") is None


@pytest.mark.asyncio
async def test_ta_bot_flip_without_changed_at_is_unverifiable_437(caplog):
    """Review of #438: a membership record missing changed_at is malformed evidence."""
    clock, cache = FakeClock(), FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    entry = PauseEntry("doji", "ta-bot", "paused", 1000, 1000, 0)
    await registry.put(entry)
    item = app_audit_item("doji", "petrosa-cio:doji", None)
    item.pop("changed_at")
    loop = _tabot_loop(clock, cache, registry, [item])
    await loop._resume_one(entry)
    assert (await registry.get("doji")).attempts == 1
    assert "ta-bot audit data item missing field: changed_at" in caplog.text


@pytest.mark.asyncio
async def test_ta_bot_reads_a_deeper_audit_window_437():
    clock, cache = FakeClock(), FakeCache()
    registry = LLMPauseRegistry(cache, clock=clock)
    entry = PauseEntry("doji", "ta-bot", "paused", 1000, 1000, 0)
    await registry.put(entry)
    loop = _tabot_loop(clock, cache, registry, [])
    await loop._resume_one(entry)
    assert loop.http_client.get.await_args.kwargs["params"] == {"limit": 100}


class FailingPutRegistry(LLMPauseRegistry):
    """Registry whose writes can be switched to fail (petrosa-cio#481)."""

    fail = False

    async def put(self, entry):
        if self.fail:
            return False
        return await super().put(entry)


def _audit_ok():
    return response(
        200,
        {
            "success": True,
            "data": [
                app_audit_item(
                    "doji",
                    "petrosa-cio:doji",
                    datetime.fromtimestamp(0, UTC).isoformat(),
                )
            ],
        },
    )


async def _failing_setup(entry, http_response):
    clock = FakeClock()
    cache = FakeCache()
    registry = FailingPutRegistry(cache, clock=clock)
    await registry.put(entry)
    registry.fail = True
    http = MagicMock(get=AsyncMock(return_value=_audit_ok()))
    http.request = AsyncMock(return_value=http_response)
    nats = AsyncMock()
    loop = build_loop(clock, cache, registry, http=http, nats=nats)
    return loop, registry, nats


@pytest.mark.asyncio
async def test_registry_write_failure_defers_resume_success_event(monkeypatch):
    metrics: list[str] = []
    monkeypatch.setattr(AutoResumeLoop, "_metric", staticmethod(metrics.append))
    entry = PauseEntry("doji", "ta-bot", "paused", 0, 0, 0)
    loop, registry, nats = await _failing_setup(entry, response(200, {"success": True}))
    await loop.tick()
    nats.publish.assert_not_awaited()
    assert "succeeded" not in metrics
    assert "registry_write_failed_resume_success" in metrics
    saved = await registry.get("doji")
    assert saved is not None and saved.status == "paused"
    registry.fail = False
    loop.cache.values.pop("cio:auto_resume:lock:doji", None)
    await loop.tick()
    saved = await registry.get("doji")
    assert saved is not None and saved.status == "resumed"
    nats.publish.assert_awaited_once()


@pytest.mark.asyncio
async def test_registry_write_failure_defers_rate_limit_backoff(monkeypatch):
    metrics: list[str] = []
    monkeypatch.setattr(AutoResumeLoop, "_metric", staticmethod(metrics.append))
    entry = PauseEntry("doji", "ta-bot", "paused", 0, 0, 0)
    loop, registry, nats = await _failing_setup(
        entry, response(429, {"retry_after": 5})
    )
    await loop.tick()
    assert "registry_write_failed_rate_limited" in metrics
    saved = await registry.get("doji")
    assert saved is not None and saved.status == "paused"
    assert saved.next_attempt_at == 0
    nats.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_registry_write_failure_defers_failure_backoff(monkeypatch):
    metrics: list[str] = []
    monkeypatch.setattr(AutoResumeLoop, "_metric", staticmethod(metrics.append))
    entry = PauseEntry("doji", "ta-bot", "paused", 0, 0, 0)
    loop, registry, nats = await _failing_setup(entry, response(500, {}))
    await loop.tick()
    assert "registry_write_failed_failure_backoff" in metrics
    saved = await registry.get("doji")
    assert saved is not None and saved.attempts == 0
    nats.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_registry_write_failure_defers_gave_up_alert(monkeypatch):
    metrics: list[str] = []
    monkeypatch.setattr(AutoResumeLoop, "_metric", staticmethod(metrics.append))
    entry = PauseEntry("doji", "ta-bot", "paused", 0, 0, 0, attempts=MAX_ATTEMPTS)
    loop, registry, nats = await _failing_setup(entry, response(500, {}))
    await loop.tick()
    assert "registry_write_failed_gave_up" in metrics
    assert "gave_up" not in metrics
    saved = await registry.get("doji")
    assert saved is not None and saved.status == "paused"
    nats.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_registry_write_failure_defers_ended_upstream_event(monkeypatch):
    metrics: list[str] = []
    monkeypatch.setattr(AutoResumeLoop, "_metric", staticmethod(metrics.append))
    clock = FakeClock()
    cache = FakeCache()
    registry = FailingPutRegistry(cache, clock=clock)
    entry = PauseEntry(
        "iceberg", "realtime-strategies", "paused", 0, 0, 0, expires_at=0
    )
    await registry.put(entry)
    registry.fail = True
    state = response(
        200,
        {
            "success": True,
            "data": {
                "state": "running",
                "changed_by": "x",
                "changed_at": datetime.fromtimestamp(500, UTC).isoformat(),
            },
        },
    )
    http = MagicMock(get=AsyncMock(return_value=state), request=AsyncMock())
    nats = AsyncMock()
    loop = AutoResumeLoop(
        registry,
        healthy_tracker(clock),
        MagicMock(),
        http,
        {"realtime-strategies": "http://rts"},
        cache,
        nats,
        clock=clock,
    )
    await loop.tick()
    assert "registry_write_failed_ended_upstream" in metrics
    assert "ended_upstream" not in metrics
    saved = await registry.get("iceberg")
    assert saved is not None and saved.status == "paused"
    nats.publish.assert_not_awaited()


@pytest.mark.asyncio
async def test_registry_write_failure_defers_renewed_event(monkeypatch):
    metrics: list[str] = []
    monkeypatch.setattr(AutoResumeLoop, "_metric", staticmethod(metrics.append))
    clock = FakeClock()
    registry = AsyncMock()
    registry.renew_pause.return_value = True
    registry.put.return_value = False
    evaluator = MagicMock()
    evaluator.pause_evidence.return_value = {"ingest": {"verdict": "unhealthy"}}
    loop = AutoResumeLoop(
        registry,
        healthy_tracker(clock),
        MagicMock(),
        MagicMock(),
        {"realtime-strategies": "http://realtime"},
        MagicMock(),
        AsyncMock(),
        evaluator_subscriber=evaluator,
        clock=clock,
    )
    monkeypatch.setattr(loop, "_extend_upstream_pause", AsyncMock(return_value=False))
    entry = PauseEntry(
        "iceberg_detector",
        "realtime-strategies",
        "paused",
        0,
        0,
        1800,
        guarded_evidence={"ingest": {"verdict": "unhealthy"}},
    )
    assert await loop._recheck_guarded_reasons(entry) is True
    assert "registry_write_failed_renew" in metrics
    assert "renewed" not in metrics
    loop.nats_client.publish.assert_not_awaited()
