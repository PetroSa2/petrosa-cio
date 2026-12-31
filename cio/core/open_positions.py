"""Open positions as data-manager stores them, read to restore the review loop after a restart."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

OPEN_POSITIONS_PATH = "/api/v1/trading/positions"
#: The route's own maximum. It has no cursor, so a full page may not be all of them.
PAGE_LIMIT = 500


@dataclass(frozen=True)
class OpenPosition:
    """One open row. ``position_id`` is the trade engine's id: no store keeps the id CIO gave the intent."""

    strategy_id: str
    position_id: str
    symbol: str | None
    opened_at: datetime


@dataclass(frozen=True)
class OpenPositions:
    """The usable rows, newest first."""

    positions: list[OpenPosition]
    #: Every open id, also of rows that are not usable.
    ids: frozenset[str]
    #: Rows without an id, a known strategy or a readable entry time.
    unusable: int
    #: False when the page was full, so an id that is missing may still be open.
    complete: bool


OpenPositionsReader = Callable[[], Awaitable[OpenPositions]]


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _utc(value: Any) -> datetime | None:
    """The store returns UTC times without an offset."""
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _parse(row: Any) -> OpenPosition | None:
    if not isinstance(row, dict):
        return None
    strategy_id = _text(row.get("strategy_id"))
    position_id = _text(row.get("position_id"))
    opened_at = _utc(row.get("entry_time"))
    if not position_id or opened_at is None:
        return None
    if not strategy_id or strategy_id.lower() == "unknown":
        return None
    return OpenPosition(
        strategy_id, position_id, _text(row.get("symbol")) or None, opened_at
    )


def open_positions_reader(
    http_client: Any, data_manager_url: str
) -> OpenPositionsReader:
    """A reader on CIO's data-manager client, with that client's timeouts and headers. It raises when it fails."""

    async def read() -> OpenPositions:
        response = await http_client.get(
            f"{data_manager_url}{OPEN_POSITIONS_PATH}",
            params={"status": "open,partially_closed", "limit": PAGE_LIMIT},
        )
        response.raise_for_status()
        rows = response.json()["data"]
        if not isinstance(rows, list):
            raise ValueError("open positions: 'data' is not a list")
        parsed = [p for p in map(_parse, rows) if p is not None]
        return OpenPositions(
            positions=parsed,
            ids=frozenset(
                _text(r.get(field))
                for r in rows
                if isinstance(r, dict)
                for field in ("position_id", "strategy_position_id", "client_order_id")
                if _text(r.get(field))
            ),
            unusable=len(rows) - len(parsed),
            complete=len(rows) < PAGE_LIMIT,
        )

    return read
