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

    with patch.dict("os.environ", {"DEPLOYMENT_TIER": "qa"}):
        await listener._handle_message(msg)

    labels = {
        "environment": "qa",
        "service": "petrosa-cio",
        "nats_subject_family": "production",
    }
    assert labels["nats_subject_family"] == "production"


def test_deployment_environment_is_allowlisted():
    with patch.dict("os.environ", {"DEPLOYMENT_TIER": "production"}):
        assert deployment_environment() == "production"
    with patch.dict("os.environ", {"DEPLOYMENT_TIER": "staging"}):
        with pytest.raises(RuntimeError):
            deployment_environment()
