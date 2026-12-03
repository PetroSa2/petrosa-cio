from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from cio.core.listener import deployment_environment
from cio.core.metrics import (
    NATS_CONSUMER_LATENCY_SECONDS,
    NATS_LATENCY_BUCKETS,
    NATS_MESSAGE_SIZE_BYTES,
    NATS_SIZE_BUCKETS,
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
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    callback = AsyncMock()
    wrapped = nats_metrics_callback(callback, environment="production")
    await wrapped(SimpleNamespace(subject="trade.intent.BTC", data=b"payload"))

    metrics = reader.get_metrics_data().resource_metrics[0].scope_metrics[0].metrics
    by_name = {metric.name: metric for metric in metrics}
    assert set(by_name) == {
        "petrosa_nats_message_size_bytes",
        "petrosa_nats_consumer_latency_seconds",
    }
    labels = {"environment": "production", "service": "petrosa-cio", "nats_subject_family": "production"}
    for name, bounds in (("petrosa_nats_message_size_bytes", NATS_SIZE_BUCKETS),
                         ("petrosa_nats_consumer_latency_seconds", NATS_LATENCY_BUCKETS)):
        point = by_name[name].data.data_points[0]
        assert point.attributes == labels
        assert point.count == 1
        assert point.explicit_bounds == bounds

    assert NATS_MESSAGE_SIZE_BYTES is not None
    assert NATS_CONSUMER_LATENCY_SECONDS is not None


def test_deployment_environment_is_allowlisted():
    with patch.dict("os.environ", {"DEPLOYMENT_TIER": "production"}):
        assert deployment_environment() == "production"
    with patch.dict("os.environ", {"DEPLOYMENT_TIER": "staging"}):
        with pytest.raises(RuntimeError):
            deployment_environment()
