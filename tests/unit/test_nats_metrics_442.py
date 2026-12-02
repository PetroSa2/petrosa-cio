from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from cio.core.listener import NATSListener, deployment_environment


@pytest.mark.asyncio
async def test_nats_metrics_use_bounded_labels_and_payload_size():
    listener = NATSListener(MagicMock(), MagicMock(), MagicMock(), MagicMock())
    msg = MagicMock()
    msg.subject = "trade.intent.BTC-USD-secret"
    msg.data = b"{}"
    msg.headers = None
    listener._process_message = AsyncMock()

    with (
        patch.dict("os.environ", {"DEPLOYMENT_TIER": "qa"}),
        patch("cio.core.listener.NATS_MESSAGE_SIZE_BYTES") as size,
        patch("cio.core.listener.NATS_CONSUMER_LATENCY_SECONDS") as latency,
    ):
        await listener._handle_message(msg)

    labels = {
        "environment": "qa",
        "service": "petrosa-cio",
        "nats_subject_family": "production",
    }
    size.record.assert_called_once_with(2, labels)
    latency.record.assert_called_once()
    assert latency.record.call_args.args[1] == labels
    assert latency.record.call_args.args[0] >= 0


def test_deployment_environment_is_allowlisted():
    with patch.dict("os.environ", {"DEPLOYMENT_TIER": "production"}):
        assert deployment_environment() == "production"
    with patch.dict("os.environ", {"DEPLOYMENT_TIER": "staging"}):
        with pytest.raises(RuntimeError):
            deployment_environment()
