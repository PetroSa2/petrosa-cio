"""An opening intent that names no strategy never reaches tradeengine (#497)."""

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cio.core.listener import NATSListener

OPENING = {"symbol": "BTCUSDT", "action": "buy", "confidence": 0.8}
MISSING = object()


def _listener() -> Any:
    arbiter = MagicMock()
    arbiter.check = AsyncMock(return_value=(True, "ok"))
    return NATSListener(
        nats_client=MagicMock(),
        enforcer=MagicMock(audit=AsyncMock()),
        context_builder=MagicMock(build=AsyncMock()),
        router=MagicMock(route=AsyncMock()),
        arbiter=arbiter,
    )


async def _send(listener: Any, payload: dict) -> MagicMock:
    msg = MagicMock(
        subject="cio.intent.trading.x", headers=None, data=json.dumps(payload).encode()
    )
    with patch(
        "cio.core.listener.INTENTS_WITHOUT_STRATEGY", create=True
    ) as refused_total:
        await listener._process_message(msg)
    return refused_total


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "strategy_id", [MISSING, None, "", "  ", "unknown", " Unknown ", "none", "null"]
)
async def test_opening_intent_without_a_strategy_is_refused(strategy_id, caplog):
    payload = dict(OPENING)
    if strategy_id is not MISSING:
        payload["strategy_id"] = strategy_id
    listener = _listener()

    refused_total = await _send(listener, payload)

    listener.arbiter.check.assert_not_awaited()  # no dedup or bias state from it
    listener.context_builder.build.assert_not_awaited()
    listener.router.route.assert_not_awaited()
    refused_total.add.assert_called_once_with(1)
    assert "MISSING_STRATEGY_ID" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {**OPENING, "strategy_id": "ema_momentum_reversal"},
        {**OPENING, "strategy_id": "Iceberg Order Detector"},
        {"symbol": "BTCUSDT", "action": "close"},
        {"symbol": "BTCUSDT", "side": "close_long", "strategy_id": "unknown"},
        {"symbol": "BTCUSDT", "action": "sell", "reduce_only": True},
    ],
)
async def test_named_and_closing_intents_still_pass(payload):
    listener = _listener()

    refused_total = await _send(listener, payload)

    listener.router.route.assert_awaited_once()
    refused_total.add.assert_not_called()
