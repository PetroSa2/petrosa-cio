"""Background client that persists CIO gate decisions through data-manager (petrosa-cio#482).

``DecisionLog.enqueue`` is synchronous and never waits: it puts one compact entry on a bounded queue
and returns. One worker task posts the entries to ``POST /api/v1/decision-log`` with a short timeout.
A full queue, a timeout, a 5xx or any other error drops the entry and increments a counter. Nothing
here can change the gate outcome, the action or the routing latency.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import TYPE_CHECKING, Any

import httpx

from cio.core.http_transport import ReadRetryTransport
from cio.core.internal_headers import internal_headers
from cio.core.metrics import meter

if TYPE_CHECKING:
    from cio.core.decision_store import DecisionRecord

logger = logging.getLogger(__name__)

DEFAULT_DM_URL = "http://petrosa-data-manager:80"
DEFAULT_DM_URL = "http://petrosa-data-manager:80"
# data-manager accepts only these verified caller names on the decision-log route; QA (cio-qa) is refused.
ALLOWED_CALLERS = frozenset({"cio", "petrosa-cio"})
DECISION_LOG_PATH = "/api/v1/decision-log"
DEFAULT_QUEUE_SIZE = 1000
DEFAULT_TIMEOUT_SECONDS = 2.0
MAX_TRACE_CHARS = 2000

PETROSA_CIO_DECISION_LOG_DROPPED = meter.create_counter(
    "petrosa_cio_decision_log_dropped_total",
    description="CIO gate decisions not persisted to data-manager, by reason",
)
PETROSA_CIO_DECISION_LOG_WRITTEN = meter.create_counter(
    "petrosa_cio_decision_log_written_total",
    description="CIO gate decisions persisted to data-manager",
)


def build_entry(
    record: DecisionRecord, symbol: str | None, timeframe: str | None
) -> dict[str, Any]:
    """Map a DecisionRecord to the data-manager entry. Symbol and timeframe are omitted when unknown."""
    context: dict[str, Any] = {
        "strategy_id": record.strategy_id,
        "confidence": record.confidence,
        "arbiter": record.arbiter,
        "rejection_source": record.rejection_source,
        "strategy_revision_id": record.strategy_revision_id,
        "decided_leverage": record.decided_leverage,
        "new_notional_usd": record.new_notional_usd,
        "reasoning_trace": (record.reasoning_trace or "")[:MAX_TRACE_CHARS],
    }
    if symbol:
        context["symbol"] = symbol
    if timeframe:
        context["timeframe"] = timeframe
    return {
        "decision_id": record.decision_id,
        "decided_at": record.timestamp.isoformat(),
        "decision": record.action,
        "context": {k: v for k, v in context.items() if v is not None},
    }


class DecisionLog:
    def __init__(
        self,
        base_url: str | None = None,
        max_queue: int = DEFAULT_QUEUE_SIZE,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        root = base_url or os.getenv("DATA_MANAGER_URL") or DEFAULT_DM_URL
        self._url = root.rstrip("/") + DECISION_LOG_PATH
        self._enabled = os.getenv("DM_SERVICE_NAME", "petrosa-cio") in ALLOWED_CALLERS
        if not self._enabled:
            logger.info(
                "decision_log disabled: DM_SERVICE_NAME is not an allowed caller"
            )
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=max_queue)
        self._timeout = timeout
        self._client = client
        self._worker: asyncio.Task[None] | None = None

    def enqueue(self, entry: dict[str, Any]) -> bool:
        """Queue one entry without blocking. Returns False when it was dropped."""
        if not self._enabled:
            self._drop("caller_not_allowed")
            return False
        try:
            if self._worker is None or self._worker.done():
                self._worker = asyncio.get_running_loop().create_task(self._run())
            self._queue.put_nowait(entry)
            return True
        except asyncio.QueueFull:
            self._drop("queue_full")
        except Exception:  # never let the log touch routing
            logger.warning("decision_log enqueue failed", exc_info=True)
            self._drop("enqueue_error")
        return False

    @staticmethod
    def _drop(reason: str) -> None:
        PETROSA_CIO_DECISION_LOG_DROPPED.add(1, {"reason": reason})

    async def _post(self, entry: dict[str, Any]) -> None:
        try:
            if self._client is None:
                self._client = httpx.AsyncClient(
                    timeout=self._timeout, transport=ReadRetryTransport()
                )
            response = await self._client.post(
                self._url,
                json=entry,
                headers=internal_headers(),
                timeout=self._timeout,
            )
            if response.status_code >= 400:
                self._drop(f"http_{response.status_code // 100}xx")
                logger.warning(
                    "decision_log write rejected status=%s decision_id=%s",
                    response.status_code,
                    entry.get("decision_id"),
                )
                return
            PETROSA_CIO_DECISION_LOG_WRITTEN.add(1)
        except httpx.TimeoutException:
            self._drop("timeout")
        except Exception as exc:
            self._drop("error")
            logger.warning("decision_log write failed: %s", type(exc).__name__)

    async def _run(self) -> None:
        while True:
            entry = await self._queue.get()
            try:
                await self._post(entry)
            finally:
                self._queue.task_done()

    async def aclose(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
        if self._client is not None:
            await self._client.aclose()
