"""A connection the server closed while idle does not cost CIO its strategy statistics (#494)."""

import asyncio
import json
import socket
import struct
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from cio.core.context_builder import ContextBuilder
from cio.core.http_transport import ReadRetryTransport

UVICORN_KEEP_ALIVE_S = 5.0
BODY = json.dumps(
    {"stats": {"win_rate": 0.61}, "metadata": {"source": "test"}}
).encode()
OK = (
    b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n"
    b"content-length: %d\r\n\r\n%s" % (len(BODY), BODY)
)


def _content_length(head: bytes) -> int:
    for line in head.lower().split(b"\r\n"):
        if line.startswith(b"content-length:"):
            return int(line.split(b":", 1)[1])
    return 0


@asynccontextmanager
async def _server(
    hangs_up: Callable[[int, int], bool], *, reset: bool = False
) -> AsyncIterator[tuple[str, list[str]]]:
    """A real server; ``hangs_up(connection, request)`` closes without answering, as uvicorn does in the race.

    The client sees a clean close, or a connection reset with ``reset``.
    """
    seen: list[str] = []
    connections = 0

    async def handle(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        nonlocal connections
        connections += 1
        connection, request = connections, 0
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                request += 1
                seen.append(head.split(b" ", 1)[0].decode())
                # Closing with an unread body makes the kernel send a reset, which can overtake the clean close.
                await reader.readexactly(_content_length(head))
                if hangs_up(connection, request):
                    if reset:
                        sock = writer.get_extra_info("socket")
                        linger = struct.pack("ii", 1, 0)  # close() sends a reset
                        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, linger)
                    return
                writer.write(OK)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            return
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}", seen
    finally:
        server.close()


def _builder(url: str) -> ContextBuilder:
    return ContextBuilder(
        data_manager_url=url, tradeengine_url=url, vector_client=MagicMock()
    )


@pytest.mark.asyncio
async def test_stats_survive_a_connection_the_server_closed():
    # The first connection answers once and hangs up on its second request.
    async with _server(lambda connection, request: request == 2) as (url, seen):
        builder = _builder(url)
        await builder._fetch_strategy_stats("spread_liquidity", "warm-up")
        gaps: list = []
        stats = await builder._fetch_strategy_stats("spread_liquidity", "c", gaps=gaps)
        await builder.client.aclose()

    assert stats.win_rate == 0.61
    assert not [gap for gap in gaps if "fetch_error" in gap.reason]
    assert seen == ["GET", "GET", "GET"]


@pytest.mark.asyncio
async def test_a_server_that_keeps_hanging_up_is_tried_twice_and_reported():
    async with _server(lambda connection, request: True) as (url, seen):
        builder = _builder(url)
        gaps: list = []
        stats = await builder._fetch_strategy_stats("spread_liquidity", "c", gaps=gaps)
        await builder.client.aclose()

    assert stats.history_status == "unavailable"
    assert "exc_type=RemoteProtocolError" in gaps[0].reason
    assert seen == ["GET", "GET"]


@pytest.mark.asyncio
async def test_a_write_is_never_repeated():
    async with _server(lambda connection, request: True) as (url, seen):
        builder = _builder(url)
        with pytest.raises(httpx.RemoteProtocolError):
            await builder.client.post(url, json={})
        await builder.client.aclose()

    assert seen == ["POST"]


@pytest.mark.asyncio
async def test_stats_survive_a_connection_the_server_reset():
    # uvicorn closes an idle connection while the request is on its way: the kernel answers with a reset.
    async with _server(lambda connection, request: request == 2, reset=True) as (
        url,
        seen,
    ):
        builder = _builder(url)
        await builder._fetch_strategy_stats("spread_liquidity", "warm-up")
        gaps: list = []
        stats = await builder._fetch_strategy_stats("spread_liquidity", "c", gaps=gaps)
        await builder.client.aclose()

    assert stats.win_rate == 0.61
    assert not [gap for gap in gaps if "fetch_error" in gap.reason]
    assert seen == ["GET", "GET", "GET"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "sent"), [("GET", 2), ("POST", 1), ("DELETE", 1)])
async def test_only_a_read_is_repeated_after_a_reset(method: str, sent: int):
    async with _server(lambda connection, request: True, reset=True) as (url, seen):
        builder = _builder(url)
        with pytest.raises(httpx.ReadError):
            await builder.client.request(method, url)
        await builder.client.aclose()

    assert seen == [method] * sent


@pytest.mark.asyncio
async def test_a_timeout_is_not_repeated(monkeypatch: pytest.MonkeyPatch):
    calls: list[str] = []

    async def slow(_self: Any, request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        raise httpx.ReadTimeout("slow", request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", slow)
    with pytest.raises(httpx.ReadTimeout):
        await ReadRetryTransport().handle_async_request(
            httpx.Request("GET", "http://127.0.0.1:1")
        )

    assert calls == ["GET"]


@pytest.mark.asyncio
async def test_idle_connections_are_dropped_before_the_server_drops_them():
    builder = _builder("http://127.0.0.1:1")
    transport: Any = builder.client._transport
    await builder.client.aclose()

    assert 0 < transport._pool._keepalive_expiry < UVICORN_KEEP_ALIVE_S
