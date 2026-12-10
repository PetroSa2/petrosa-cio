"""petrosa-cio#482: gate decisions go to data-manager without touching routing."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from cio.core import decision_log as dl
from cio.core.decision_log import DecisionLog, build_entry
from cio.core.decision_store import DecisionRecord, DecisionStore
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


def _make_decision(action: ActionType) -> DecisionResult:
    return DecisionResult(
        hard_blocked=False,
        ev_passes=True,
        cost_viable=True,
        regime_confidence=ConfidenceLevel.HIGH,
        regime_fit=RegimeFit.GOOD,
        strategy_health=HealthStatus.HEALTHY,
        activation_recommendation=ActivationRecommendation.RUN,
        action=action,
        justification="decision-log test",
        thought_trace="trace",
    )


def _make_context(*, bundle=None) -> TriggerContext:
    ctx = MagicMock(spec=TriggerContext)
    ctx.strategy_id = "strat-log"
    ctx.decision_id = "decision-log-482"
    ctx.correlation_id = "corr-log-482"
    ctx.trigger_payload = {"symbol": "BTCUSDT"}
    ctx.strategy_revision_id = "srev_aaaaaaaaaaaa_bbbbbbbbbbbb"
    ctx.pre_decision_context = bundle
    return ctx


def _entry(i: int = 0) -> dict:
    return {"decision_id": f"d{i}", "decided_at": "2026-12-10T00:00:00+00:00"}


def _dropped(monkeypatch) -> list[str]:
    reasons: list[str] = []
    counter = MagicMock()
    counter.add.side_effect = lambda _n, attrs=None: reasons.append(attrs["reason"])
    monkeypatch.setattr(dl, "PETROSA_CIO_DECISION_LOG_DROPPED", counter)
    return reasons


async def _drain(log: DecisionLog) -> None:
    await asyncio.wait_for(log._queue.join(), timeout=2)


def test_build_entry_shape():
    rec = DecisionRecord(
        strategy_id="s", action="EXECUTE", reasoning_trace="t", confidence=0.9
    )
    entry = build_entry(rec, "BTCUSDT", None)
    assert entry["decision_id"] == rec.decision_id
    assert entry["decision"] == "EXECUTE"
    assert entry["context"]["symbol"] == "BTCUSDT"
    assert "timeframe" not in entry["context"]
    assert all("." not in k and "$" not in k for k in entry["context"])


@pytest.mark.asyncio
async def test_posts_entry_with_auth_headers(monkeypatch):
    monkeypatch.setenv("DM_SERVICE_NAME", "petrosa-cio")
    client = AsyncMock()
    client.post.return_value = httpx.Response(200, json={})
    log = DecisionLog(base_url="http://dm", client=client)
    assert log.enqueue(_entry()) is True
    await _drain(log)
    url = client.post.call_args.args[0]
    assert url == "http://dm/api/v1/decision-log"
    headers = client.post.call_args.kwargs["headers"]
    assert headers["X-Petrosa-Issuer"] == "CIO"
    assert headers["X-Petrosa-Service"] == "petrosa-cio"
    await log.aclose()


@pytest.mark.asyncio
async def test_queue_full_drops_and_counts(monkeypatch):
    reasons = _dropped(monkeypatch)
    gate = asyncio.Event()
    client = AsyncMock()

    async def slow_post(*_a, **_k):
        await gate.wait()
        return httpx.Response(200, json={})

    client.post.side_effect = slow_post
    log = DecisionLog(base_url="http://dm", max_queue=1, client=client)
    results = [log.enqueue(_entry(i)) for i in range(3)]
    await asyncio.sleep(0)  # the worker takes the first entry
    results.append(log.enqueue(_entry(9)))
    assert results.count(False) >= 1
    assert "queue_full" in reasons
    gate.set()
    await log.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("effect", "reason"),
    [
        (httpx.ReadTimeout("slow"), "timeout"),
        (httpx.Response(503), "http_5xx"),
        (httpx.Response(403), "http_4xx"),
        (RuntimeError("boom"), "error"),
    ],
)
async def test_post_failure_counts_and_worker_survives(monkeypatch, effect, reason):
    reasons = _dropped(monkeypatch)
    client = AsyncMock()
    client.post.side_effect = [effect, httpx.Response(200, json={})]
    log = DecisionLog(base_url="http://dm", client=client)
    log.enqueue(_entry(1))
    log.enqueue(_entry(2))
    await _drain(log)
    assert reasons == [reason]
    assert client.post.call_count == 2
    await log.aclose()


@pytest.mark.asyncio
async def test_route_does_not_await_write_and_keeps_outcome():
    """A write that never finishes must not delay or change route()."""
    never = asyncio.Event()
    client = AsyncMock()

    async def hang(*_a, **_k):
        await never.wait()

    client.post.side_effect = hang
    log = DecisionLog(base_url="http://dm", client=client)
    store = DecisionStore()
    router = OutputRouter(
        nats_client=AsyncMock(),
        vector_client=AsyncMock(),
        ta_bot_url="http://ta-bot",
        decision_store=store,
        decision_log=log,
    )
    with patch.dict(os.environ, {"DRY_RUN": "false"}):
        await asyncio.wait_for(
            router.route(_make_context(bundle=None), _make_decision(ActionType.ADMIT)),
            timeout=2,
        )
    assert log._queue.qsize() + client.post.call_count == 1
    recent = store.recent(datetime.now(UTC) - timedelta(minutes=1))
    assert [r.action for r in recent] == [ActionType.ADMIT.value]
    await log.aclose()


@pytest.mark.asyncio
async def test_n_routes_make_n_distinct_entries():
    log = DecisionLog(base_url="http://dm", client=AsyncMock())
    seen: list[dict] = []
    router = OutputRouter(
        nats_client=AsyncMock(),
        vector_client=AsyncMock(),
        ta_bot_url="http://ta-bot",
        decision_log=log,
    )
    with (
        patch.dict(os.environ, {"DRY_RUN": "false"}),
        patch.object(log, "enqueue", side_effect=seen.append),
    ):
        for i in range(3):
            ctx = _make_context(bundle=None)
            ctx.decision_id = f"dec-{i}"
            await router.route(ctx, _make_decision(ActionType.ADMIT))
    assert [e["decision_id"] for e in seen] == ["dec-0", "dec-1", "dec-2"]


def test_enqueue_without_running_loop_drops_and_never_raises(monkeypatch):
    reasons = _dropped(monkeypatch)
    log = DecisionLog(base_url="http://dm", client=AsyncMock())
    assert log.enqueue(_entry()) is False
    assert reasons == ["enqueue_error"]


def test_build_entry_keeps_timeframe():
    rec = DecisionRecord(
        strategy_id="s", action="VETO", reasoning_trace="t", confidence=0.3
    )
    assert build_entry(rec, None, "15m")["context"]["timeframe"] == "15m"


@pytest.mark.asyncio
async def test_creates_client_lazily_and_counts_connect_error(monkeypatch):
    reasons = _dropped(monkeypatch)
    log = DecisionLog(base_url="http://127.0.0.1:1", timeout=0.5)
    log.enqueue(_entry())
    await _drain(log)
    assert reasons and reasons[0] in {"error", "timeout"}
    await log.aclose()


@pytest.mark.asyncio
async def test_qa_identity_is_skipped_without_posting(monkeypatch):
    monkeypatch.setenv("DM_SERVICE_NAME", "cio-qa")
    reasons = _dropped(monkeypatch)
    client = AsyncMock()
    log = DecisionLog(base_url="http://dm", client=client)
    assert log.enqueue(_entry()) is False
    await asyncio.sleep(0)
    assert reasons == ["caller_not_allowed"]
    assert client.post.call_count == 0
    assert log._queue.qsize() == 0


@pytest.mark.asyncio
async def test_prod_identity_is_posted(monkeypatch):
    monkeypatch.setenv("DM_SERVICE_NAME", "cio")
    client = AsyncMock()
    client.post.return_value = httpx.Response(200, json={})
    log = DecisionLog(base_url="http://dm", client=client)
    assert log.enqueue(_entry()) is True
    await _drain(log)
    assert client.post.call_count == 1
    await log.aclose()
