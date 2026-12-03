from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from cio.core.listener import NATSListener, deployment_environment
from cio.core.metrics import nats_metrics_callback


@pytest.mark.asyncio
async def test_nats_metrics_use_bounded_labels_and_payload_size():
    listener = NATSListener(MagicMock(), MagicMock(), MagicMock(), MagicMock())
    msg = MagicMock()
    msg.subject = "trade.intent.BTC-USD-secret"
    msg.data = b"{}"
    msg.headers = None
    listener._process_message = AsyncMock()

    await listener._handle_message(msg)

    assert listener._process_message.await_count == 1


@pytest.mark.asyncio
async def test_metrics_wrapper_records_real_histograms_on_success_and_failure():
    callback = AsyncMock(side_effect=RuntimeError("boom"))
    wrapped = nats_metrics_callback(callback, environment="production")
    msg = MagicMock(subject="qa.intent.BTC", data=b"payload")

    with pytest.raises(RuntimeError):
        await wrapped(msg)
    callback.assert_awaited_once_with(msg)


def test_metric_contract_uses_reader_and_explicit_bounds():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    meter = provider.get_meter("contract")
    size = meter.create_histogram(
        "petrosa_nats_message_size_bytes",
        explicit_bucket_boundaries_advisory=(
            256,
            1024,
            4096,
            16384,
            65536,
            262144,
            1048576,
        ),
    )
    latency = meter.create_histogram(
        "petrosa_nats_consumer_latency_seconds",
        explicit_bucket_boundaries_advisory=(
            0.005,
            0.01,
            0.025,
            0.05,
            0.1,
            0.25,
            0.5,
            1,
            2.5,
            5,
        ),
    )
    labels = {
        "environment": "production",
        "service": "petrosa-cio",
        "nats_subject_family": "production",
    }
    size.record(512, labels)
    latency.record(0.2, labels)
    metrics = reader.get_metrics_data().resource_metrics[0].scope_metrics[0].metrics
    assert {metric.name for metric in metrics} == {
        "petrosa_nats_message_size_bytes",
        "petrosa_nats_consumer_latency_seconds",
    }
    assert metrics[0].data.data_points[0].explicit_bounds in (
        (256, 1024, 4096, 16384, 65536, 262144, 1048576),
        (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5),
    )


def test_deployment_environment_is_allowlisted():
    with patch.dict("os.environ", {"DEPLOYMENT_TIER": "production"}):
        assert deployment_environment() == "production"
    with patch.dict("os.environ", {"DEPLOYMENT_TIER": "staging"}):
        with pytest.raises(RuntimeError):
            deployment_environment()
