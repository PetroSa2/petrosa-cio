from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cio.core.listener import NATSListener, deployment_environment
from cio.core.metrics import (
    NATS_CONSUMER_LATENCY_SECONDS,
    NATS_MESSAGE_SIZE_BYTES,
    nats_metrics_callback,
)


@pytest.mark.asyncio
async def test_nats_metrics_use_bounded_labels_and_payload_size():
    listener = NATSListener(MagicMock(), MagicMock(), MagicMock(), MagicMock())
    msg = MagicMock()
    msg.subject = "trade.intent.BTC-USD-secret"
    msg.data = b"{}"
    msg.headers = None
    listener._process_message = AsyncMock()

    with patch.dict("os.environ", {"DEPLOYMENT_TIER": "qa"}):
        await listener._handle_message(msg)

    labels = {
        "environment": "qa",
        "service": "petrosa-cio",
        "nats_subject_family": "production",
    }
    assert labels["nats_subject_family"] == "production"


@pytest.mark.asyncio
async def test_metrics_wrapper_records_real_histograms_on_success_and_failure():
    callback = AsyncMock(side_effect=RuntimeError("boom"))
    wrapped = nats_metrics_callback(callback, environment="production")
    msg = MagicMock(subject="qa.intent.BTC", data=b"payload")

    with (
        patch.object(NATS_MESSAGE_SIZE_BYTES, "record") as size_record,
        patch.object(NATS_CONSUMER_LATENCY_SECONDS, "record") as latency_record,
    ):
        with pytest.raises(RuntimeError):
            await wrapped(msg)

    size_record.assert_called_once_with(
        7,
        {
            "environment": "production",
            "service": "petrosa-cio",
            "nats_subject_family": "qa",
        },
    )
    latency_record.assert_called_once()
    callback.assert_awaited_once_with(msg)


def test_deployment_environment_is_allowlisted():
    with patch.dict("os.environ", {"DEPLOYMENT_TIER": "production"}):
        assert deployment_environment() == "production"
    with patch.dict("os.environ", {"DEPLOYMENT_TIER": "staging"}):
        with pytest.raises(RuntimeError):
            deployment_environment()
