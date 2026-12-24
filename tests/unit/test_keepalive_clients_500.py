"""Every long-lived client of an internal service survives an idle connection the server closed (#500)."""

from collections.abc import Awaitable, Callable
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest
from test_keepalive_race_494 import UVICORN_KEEP_ALIVE_S, _server

from cio.core.decision_log import DecisionLog
from cio.core.durable_state import DataManagerStateStore
from cio.core.envelope_fetcher import EnvelopeFetcher
from cio.core.router import OutputRouter


def _store(url: str) -> Any:
    return DataManagerStateStore(url, "cio")


def _fetcher(url: str) -> Any:
    return EnvelopeFetcher(url)


def _router(url: str) -> Any:
    return OutputRouter(
        MagicMock(), MagicMock(), ta_bot_url=url, realtime_strategies_url=url
    )


def _log(url: str) -> Any:
    return DecisionLog(base_url=url)


async def _read_envelope(fetcher: Any, url: str) -> None:
    fetcher.invalidate()
    await fetcher.get_active("s1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("make", "read"),
    [
        (_store, lambda store, url: store.get("s1")),
        (_store, lambda store, url: store.all()),
        (_fetcher, _read_envelope),
        (_router, lambda router, url: router.http_client.get(url)),
    ],
    ids=["store-get", "store-all", "envelope", "router"],
)
async def test_a_read_survives_a_connection_the_server_closed(
    make: Callable[[str], Any], read: Callable[[Any, str], Awaitable[Any]]
):
    # The first connection answers once and hangs up on its second request.
    async with _server(lambda connection, request: request == 2) as (url, seen):
        client = make(url)
        await read(client, url)
        await read(client, url)

    assert seen == ["GET", "GET", "GET"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("make", "write", "method"),
    [
        (_store, lambda store, url: store.put("s1", "{}"), "PUT"),
        (_store, lambda store, url: store.delete("s1"), "DELETE"),
        (_router, lambda router, url: router.http_client.post(url, json={}), "POST"),
        (_router, lambda router, url: router.http_client.put(url, json={}), "PUT"),
    ],
    ids=["store-put", "store-delete", "router-post", "router-put"],
)
async def test_a_write_is_sent_once(
    make: Callable[[str], Any],
    write: Callable[[Any, str], Awaitable[Any]],
    method: str,
):
    async with _server(lambda connection, request: True) as (url, seen):
        with pytest.raises(httpx.RemoteProtocolError):
            await write(make(url), url)

    assert seen == [method]


@pytest.mark.asyncio
async def test_a_decision_log_entry_is_sent_once():
    async with _server(lambda connection, request: True) as (url, seen):
        await _log(url)._post({"decision_id": "d1"})

    assert seen == ["POST"]


@pytest.mark.asyncio
@pytest.mark.parametrize("make", [_store, _fetcher, _router, _log])
async def test_idle_connections_are_dropped_before_the_server_drops_them(
    make: Callable[[str], Any],
):
    async with _server(lambda connection, request: False) as (url, _):
        owner = make(url)
        if make is _log:
            await owner._post({"decision_id": "d1"})  # its client is made on first use
        client = owner.http_client if make is _router else owner._client

        assert 0 < client._transport._pool._keepalive_expiry < UVICORN_KEEP_ALIVE_S
        await client.aclose()
