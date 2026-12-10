import os
from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.fixture(autouse=True)
def setup_test_env():
    """Ensure test environment variables are set."""
    os.environ["LLM_PROVIDER"] = "mock"
    os.environ["VECTOR_PROVIDER"] = "mock"
    os.environ["NATS_URL"] = "nats://localhost:4222"
    os.environ["DEPLOYMENT_TIER"] = "qa"
    os.environ["REDIS_URL"] = "redis://localhost:6379"
    os.environ["DATA_MANAGER_URL"] = "http://data-manager"
    os.environ["TRADEENGINE_URL"] = "http://tradeengine"
    os.environ["STRATEGY_API_URL"] = "http://strategy-api"
    yield


@pytest.fixture(autouse=True)
def reset_shared_portfolio_tracker():
    """The orchestrator records admissions (and cold-start notional) in a process-wide tracker; a test must not
    see another test's positions in its context."""
    from cio.core.portfolio_tracker import portfolio_tracker

    portfolio_tracker._positions.clear()
    yield
    portfolio_tracker._positions.clear()


@pytest.fixture(autouse=True)
def reset_primary_timeout():
    """The derived primary LLM timeout (#427) learns from every primary call in the process; a
    test must start from the labelled constant, not another test's latencies."""
    from cio.clients.llm_client import PRIMARY_TIMEOUT

    PRIMARY_TIMEOUT.reset()
    yield
    PRIMARY_TIMEOUT.reset()


@pytest.fixture
def mock_nats_client():
    """Mock for nats.aio.client.Client."""
    mock = AsyncMock()
    mock.publish = AsyncMock()
    mock.subscribe = AsyncMock()
    return mock


@pytest.fixture
def mock_redis_cache():
    """Mock for AsyncRedisCache."""
    mock = MagicMock()
    mock.get = AsyncMock(return_value=None)
    mock.set = AsyncMock()
    return mock


@pytest.fixture
def mock_httpx_client():
    """Mock for httpx.AsyncClient."""
    mock = AsyncMock()
    mock.get = AsyncMock()
    mock.post = AsyncMock()
    return mock


@pytest.fixture(autouse=True)
def fake_portfolio_retry_clock(monkeypatch):
    """The /state connect-retry waits on a fake clock (petrosa-tradeengine#840).

    Its budget is ~75 s of real time, so every test gets a fake ``_sleep`` that only advances a fake
    ``_monotonic``. Returns the clock (``[seconds]``) so a test can read the time a retry spent.
    """
    from cio.core import context_builder

    now = [0.0]

    async def fake_sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(context_builder, "_monotonic", lambda: now[0])
    monkeypatch.setattr(context_builder, "_sleep", fake_sleep)
    return now


@pytest.fixture(autouse=True)
def reset_drawdown_entry_latch():
    """The fail-closed entry latch (#481) is process-wide; a test must not see another's."""
    from cio.core.drawdown import _ENTRY_LATCH

    _ENTRY_LATCH.clear()
    yield
    _ENTRY_LATCH.clear()
