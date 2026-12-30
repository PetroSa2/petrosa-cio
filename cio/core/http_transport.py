"""HTTP transport for reads from the internal services (#494)."""

import logging

import httpx

logger = logging.getLogger(__name__)

#: uvicorn, the server on the other side, closes a connection after 5 s idle, and httpx keeps one for 5 s too. A
#: request sent just as the server closes gets no response, so CIO lets go of an idle connection first.
KEEPALIVE_EXPIRY_S = 3.0

#: How a hang-up before the response shows: a clean close, or a reset while the request was on its way. A timeout is
#: not one of them.
HANG_UP_ERRORS = (httpx.RemoteProtocolError, httpx.ReadError, httpx.WriteError)


class ReadRetryTransport(httpx.AsyncHTTPTransport):
    """Drops idle connections before the server does, and repeats a GET once when the server hung up on it."""

    def __init__(self) -> None:
        super().__init__(
            limits=httpx.Limits(
                max_connections=100,
                max_keepalive_connections=20,
                keepalive_expiry=KEEPALIVE_EXPIRY_S,
            )
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return await super().handle_async_request(request)
        except HANG_UP_ERRORS as exc:
            if request.method != "GET":
                raise  # a write may have been applied
            logger.info(
                "HTTP_READ_RETRY url=%s exc_type=%s detail=%s",
                request.url,
                type(exc).__name__,
                exc,
            )
            return await super().handle_async_request(request)
