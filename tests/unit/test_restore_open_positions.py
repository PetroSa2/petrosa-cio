"""The review loop restores the open positions of the previous process.

The rows have the shape the trade engine's ``create_position_record`` writes and data-manager's
``GET /api/v1/trading/positions`` returns. Only the HTTP transport is faked.
"""

import asyncio
import inspect
import os
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from test_main import (
    _enter_main_collaborator_patches,
    _enter_non_blocking_stop_event,
)
from test_review_market_inputs import (
    _balanced,
    _healthy_state,
    _regime_body,
)

from cio.clients.llm_client import MockLLMClient
from cio.core import position_review_loop as review_module
from cio.core.arbiter import SignalArbiter
from cio.core.context_builder import ContextBuilder
from cio.core.orchestrator import Orchestrator
from cio.core.portfolio_tracker import PortfolioTracker
from cio.core.position_review_loop import PositionKey, PositionReviewLoop
from cio.main import main

pytestmark = pytest.mark.asyncio

PATH = "/api/v1/trading/positions"


def _row(n: int, *, age_h: float = 5, **changes: Any) -> dict[str, Any]:
    opened = datetime.now(UTC) - timedelta(hours=age_h, seconds=n)
    row = {
        "position_id": f"6f1c0a52-7d0e-4c1b-9a53-{n:012d}",
        "strategy_id": "iceberg_detector",
        "exchange": "binance",
        "symbol": "ETHUSDT",
        "position_side": "LONG",
        "entry_price": 3391.4,
        "quantity": 0.031,
        "entry_time": opened.isoformat(),
        "stop_loss": 3289.66,
        "take_profit": 3527.05,
        "status": "open",
        "metadata": {
            "signal_id": f"sig-{n}",
            "strategy_id": "iceberg_detector",
            "strategy_mode": "deterministic",
            "source": "petrosa-cio",
            "timeframe": "15m",
            "confidence": 0.74,
            "decision_id": f"{n:032x}",
        },
        "exchange_position_id": None,
        "entry_order_id": str(8389766100000 + n),
        "entry_trade_ids": [str(740000 + n)],
        "commission_asset": "USDT",
        "commission_total": 0.0421,
    }
    return {**row, **changes}


class _DataManager:
    """Serves the open rows, or the queued failures first. Everything else is not stored."""

    def __init__(self, rows: list[Any], failures: Any = (), regime: Any = None) -> None:
        self.rows = rows
        self.failures = list(failures)
        self.regime = regime
        self.reads: list[httpx.URL] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == PATH:
            self.reads.append(request.url)
            if self.failures:
                failure = self.failures.pop(0)
                if isinstance(failure, Exception):
                    raise failure
                return failure
            return httpx.Response(
                200, json={"data": self.rows, "count": len(self.rows)}
            )
        if path == "/analysis/regime" and self.regime is not None:
            return httpx.Response(200, json=self.regime)
        if path == "/state":
            return httpx.Response(200, json=_healthy_state())
        return httpx.Response(404, json={"detail": "not stored"})


def _loop(server: Any, *, runner: Any = None, **kwargs: Any) -> PositionReviewLoop:
    client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    if "open_positions" in inspect.signature(PositionReviewLoop).parameters:
        from cio.core.open_positions import open_positions_reader

        kwargs["open_positions"] = open_positions_reader(client, "http://dm")
    return PositionReviewLoop(runner=runner or AsyncMock(), **kwargs)


async def _until(condition: Any) -> None:
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.005)


@pytest.fixture(autouse=True)
def _fast_retry(monkeypatch: Any) -> None:
    monkeypatch.setattr(review_module, "RESTORE_RETRY_SECONDS", 0.01, raising=False)


async def _restored(server: _DataManager, **kwargs: Any) -> list[PositionKey]:
    loop = _loop(server, **kwargs)
    await loop.start()
    await _until(lambda: loop.active_positions())
    await loop.stop()
    return loop.active_positions()


async def test_a_restart_restores_every_open_position():
    rows = [_row(n) for n in range(57)]
    server = _DataManager(rows)
    keys = await _restored(server)
    assert {k.position_id for k in keys} == {r["position_id"] for r in rows}
    assert {(k.strategy_id, k.symbol) for k in keys} == {
        ("iceberg_detector", "ETHUSDT")
    }
    assert [dict(u.params) for u in server.reads] == [
        {"status": "open,partially_closed", "limit": "500"}
    ]


async def test_a_restored_position_is_reviewed_and_outlives_the_unfilled_ttl():
    runner = AsyncMock()
    loop = _loop(
        _DataManager([_row(1)]),
        runner=runner,
        interval_seconds=0.05,
        unfilled_ttl_seconds=0.001,
    )
    await loop.start()
    await _until(lambda: runner.await_count >= 2)
    await loop.stop()
    assert runner.await_count >= 2
    assert len(loop.active_positions()) == 1


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(httpx.ConnectError("refused"), id="refused"),
        pytest.param(httpx.ReadTimeout(""), id="timeout"),
        pytest.param(httpx.Response(503, json={"detail": "down"}), id="503"),
        pytest.param(httpx.Response(200, json={"count": 0}), id="no-data-key"),
        pytest.param(httpx.Response(200, json={"data": None}), id="null-data"),
    ],
)
async def test_a_failed_first_read_is_retried(failure):
    server = _DataManager([_row(1)], failures=[failure, failure])
    assert len(await _restored(server)) == 1
    assert len(server.reads) == 3


async def test_rows_that_cannot_be_reviewed_are_skipped():
    server = _DataManager(
        [
            _row(1, strategy_id="unknown"),
            _row(2, strategy_id=None),
            _row(3, strategy_id=""),
            _row(4, position_id=None),
            _row(5, entry_time=None),
            "not a row",
            _row(6),
        ]
    )
    assert [k.position_id for k in await _restored(server)] == [_row(6)["position_id"]]


async def test_a_position_opened_by_this_process_is_not_registered_twice():
    """The router has it under CIO's id, the row has it under the trade engine's id."""
    loop = _loop(_DataManager([_row(1, age_h=-0.01), _row(2)]))
    loop.add_position("iceberg_detector", "a1b2c3d4e5f60718", symbol="ETHUSDT")
    await loop.start()
    await _until(lambda: len(loop.active_positions()) >= 2)
    await loop.stop()
    assert {k.position_id for k in loop.active_positions()} == {
        "a1b2c3d4e5f60718",
        _row(2)["position_id"],
    }


async def test_an_entry_time_without_an_offset_is_utc():
    opened = (datetime.now(UTC) - timedelta(minutes=1)).replace(tzinfo=None)
    assert len(await _restored(_DataManager([_row(1, entry_time=str(opened))]))) == 1


async def test_a_restored_position_is_retired_when_its_row_closes():
    server = _DataManager([_row(1), _row(2)])
    loop = _loop(server, interval_seconds=0.05)
    await loop.start()
    await _until(lambda: len(loop.active_positions()) == 2)
    restored = len(loop.active_positions())
    loop.add_position("iceberg_detector", "a1b2c3d4e5f60718")
    server.rows = [_row(2)]
    await _until(lambda: len(loop.active_positions()) == 2)
    await loop.stop()
    assert restored == 2
    # the closed one is gone; the other restored one and the one of this process stay
    assert {k.position_id for k in loop.active_positions()} == {
        "a1b2c3d4e5f60718",
        _row(2)["position_id"],
    }


async def test_a_failed_or_full_read_retires_nothing():
    server = _DataManager([_row(1)])
    loop = _loop(server, interval_seconds=0.02)
    await loop.start()
    await _until(lambda: loop.active_positions())
    server.failures = [httpx.ReadTimeout("")]
    server.rows = [_row(n) for n in range(100, 600)]
    reads = len(server.reads)
    await _until(lambda: len(server.reads) >= reads + 3)
    await loop.stop()
    assert [k.position_id for k in loop.active_positions()] == [_row(1)["position_id"]]


async def test_the_reads_stop_when_no_restored_position_is_left():
    server = _DataManager([_row(1)])
    loop = _loop(server, interval_seconds=0.02)
    await loop.start()
    await _until(lambda: loop.active_positions())
    server.rows = []
    await _until(lambda: not loop.active_positions())
    reads = len(server.reads)
    await asyncio.sleep(0.1)
    await loop.stop()
    assert reads >= 2
    assert len(server.reads) == reads


async def test_restoring_never_evicts_a_registered_position():
    loop = _loop(_DataManager([_row(n) for n in range(5)]), max_positions=3)
    loop.add_position("iceberg_detector", "a1b2c3d4e5f60718")
    await loop.start()
    await _until(lambda: len(loop.active_positions()) >= 3)
    await loop.stop()
    # the newest rows that fit
    assert {k.position_id for k in loop.active_positions()} == {
        "a1b2c3d4e5f60718",
        _row(0)["position_id"],
        _row(1)["position_id"],
    }


async def test_stop_ends_a_restore_that_is_waiting_to_retry(monkeypatch):
    monkeypatch.setattr(review_module, "RESTORE_RETRY_SECONDS", 60, raising=False)
    server = _DataManager([], failures=[httpx.ConnectError("refused")])
    loop = _loop(server)
    await loop.start()
    await _until(lambda: server.reads)
    await asyncio.wait_for(loop.stop(), timeout=1)
    assert len(server.reads) == 1


@pytest.mark.parametrize(("dry_run", "wired"), [("false", True), ("true", False)])
async def test_main_restores_positions_unless_it_is_a_dry_run(dry_run, wired):
    nats = AsyncMock()
    with ExitStack() as stack:
        mocks = _enter_main_collaborator_patches(stack)
        stack.enter_context(patch.dict(os.environ, {"DRY_RUN": dry_run}))
        stack.enter_context(patch("cio.main.NATS", return_value=nats))
        _enter_non_blocking_stop_event(stack)
        await main()
    kwargs = mocks["position_review_loop"].call_args.kwargs
    assert (kwargs.get("open_positions") is not None) is wired


@pytest.mark.parametrize(
    ("regime", "llm_calls"),
    [
        pytest.param(_regime_body("ETHUSDT", confidence="0.62"), 0, id="low"),
        # two calls for each review: strategy and action
        pytest.param(_balanced("ETHUSDT"), 114, id="trusted-and-not-blocked"),
    ],
)
async def test_llm_calls_of_one_review_round(monkeypatch, regime, llm_calls):
    monkeypatch.setenv("NURSE_USE_LLM_REASONING", "true")
    server = _DataManager([_row(n) for n in range(57)], regime=regime)
    builder = ContextBuilder(data_manager_url="http://dm", tradeengine_url="http://te")
    await builder.client.aclose()
    builder.client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    llm = MockLLMClient()
    orchestrator = Orchestrator(llm_client=llm, portfolio_tracker=PortfolioTracker())
    decisions: list[Any] = []

    async def audit(context: Any) -> Any:
        decisions.append(await orchestrator.run(context))
        return decisions[-1]

    arbiter = SignalArbiter(
        MagicMock(),
        context_builder=builder,
        enforcer=MagicMock(audit=audit),
        router=MagicMock(route=AsyncMock()),
    )
    loop = _loop(server, runner=arbiter.run_scheduled_review)
    await loop.start()
    await _until(lambda: len(loop.active_positions()) == 57)
    with patch.object(llm, "complete", wraps=llm.complete) as complete:
        for key in loop.active_positions():
            await loop.trigger_event(key, reason="scheduled_review_cadence")
    await loop.stop()
    await builder.close()
    assert len(decisions) == 57
    assert complete.await_count == llm_calls


@pytest.mark.asyncio
async def test_reader_ids_include_strategy_position_and_client_order_ids():
    from cio.core.open_positions import open_positions_reader

    row = {
        "strategy_id": "s",
        "position_id": "TE-1",
        "strategy_position_id": "SP-1",
        "client_order_id": "CO-1",
        "entry_time": "2026-01-01T00:00:00",
    }

    def server(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": [row]})

    client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    found = await open_positions_reader(client, "http://dm")()
    assert found.ids == {"TE-1", "SP-1", "CO-1"}
