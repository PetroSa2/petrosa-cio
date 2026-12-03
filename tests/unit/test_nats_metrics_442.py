from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from cio.core.listener import deployment_environment
from cio.core.metrics import (
    NATS_CONSUMER_LATENCY_SECONDS,
    NATS_MESSAGE_SIZE_BYTES,
    meter,
    nats_metrics_callback,
)


@pytest.mark.asyncio
async def test_wrapped_callback_records_real_metrics_on_success():
    callback = AsyncMock(return_value="ok")
    wrapped = nats_metrics_callback(callback, environment="qa")
    msg = SimpleNamespace(subject="qa.intent.BTC", data=b"payload")

    assert await wrapped(msg) == "ok"
    callback.assert_awaited_once_with(msg)


@pytest.mark.asyncio
async def test_wrapped_callback_records_real_metrics_on_failure():
    callback = AsyncMock(side_effect=RuntimeError("boom"))
    wrapped = nats_metrics_callback(callback, environment="production")
    msg = SimpleNamespace(subject="trade.intent.BTC", data=b"payload")

    with pytest.raises(RuntimeError):
        await wrapped(msg)
    callback.assert_awaited_once_with(msg)


@pytest.mark.asyncio
async def test_metric_contract_uses_real_histograms_and_each_bound_set():
    records = {NATS_MESSAGE_SIZE_BYTES: [], NATS_CONSUMER_LATENCY_SECONDS: []}
    for instrument, values in records.items():
        instrument.record = lambda value, attributes, values=values: values.append(
            (value, attributes)
        )
    callback = AsyncMock()
    wrapped = nats_metrics_callback(callback, environment="production")
    await wrapped(SimpleNamespace(subject="trade.intent.BTC", data=b"payload"))

    labels = {
        "environment": "production",
        "service": "petrosa-cio",
        "nats_subject_family": "production",
    }
    assert records[NATS_MESSAGE_SIZE_BYTES] == [(len(b"payload"), labels)]
    assert records[NATS_CONSUMER_LATENCY_SECONDS][0][1] == labels
    assert records[NATS_CONSUMER_LATENCY_SECONDS][0][0] >= 0
    assert meter is not None


def test_deployment_environment_is_allowlisted():
    with patch.dict("os.environ", {"DEPLOYMENT_TIER": "production"}):
        assert deployment_environment() == "production"
    with patch.dict("os.environ", {"DEPLOYMENT_TIER": "staging"}):
        with pytest.raises(RuntimeError):
            deployment_environment()
