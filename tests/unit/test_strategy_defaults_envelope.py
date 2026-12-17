"""Strategy defaults are read from the data-manager envelope and the flat shape."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cio.core.context_builder import ContextBuilder
from cio.models import ContextGap

PARAMS = {
    "stop_loss_pct": 1.5,
    "take_profit_pct": 3.0,
    "leverage": 5,
    "max_hold_hours": 12,
}


async def _fetch(payload):
    builder = ContextBuilder(data_manager_url="http://dm", tradeengine_url="http://te")
    mock_get = AsyncMock(
        return_value=MagicMock(
            status_code=200, raise_for_status=lambda: None, json=lambda: payload
        )
    )
    gaps: list[ContextGap] = []
    with patch.object(builder.client, "get", mock_get):
        result = await builder._fetch_strategy_defaults("s1", "cid", gaps=gaps)
    await builder.close()
    return result, gaps


@pytest.mark.asyncio
async def test_envelope_response_gives_defaults():
    result, gaps = await _fetch(
        {
            "success": True,
            "data": {"parameters": PARAMS, "version": 3, "source": "mongo"},
        }
    )
    assert result.stop_loss_pct == 1.5
    assert result.take_profit_pct == 3.0
    assert result.sl_configured is True
    assert not [g for g in gaps if g.surface == "strategy_defaults"]


@pytest.mark.asyncio
async def test_flat_response_still_works():
    result, gaps = await _fetch({"parameters": PARAMS})
    assert result.stop_loss_pct == 1.5
    assert result.leverage == 5
    assert gaps == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"success": True, "data": {"parameters": {}, "source": "none"}},
        {"success": True, "data": None},
    ],
)
async def test_empty_response_still_records_the_gap(payload):
    result, gaps = await _fetch(payload)
    assert result.sl_configured is False
    assert [g.surface for g in gaps] == ["strategy_defaults"]
