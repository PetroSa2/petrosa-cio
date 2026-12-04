from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from cio.core.alerts_consumer import AlertsConsumer
from cio.core.evaluator_subscriber import EvaluatorSubscriber
from cio.core.execution_events_consumer import ExecutionEventsConsumer
from cio.core.health_evaluator import CIOHealthEvaluator
from cio.core.heartbeat import HeartbeatResponder
from cio.core.listener import deployment_environment

NATS_LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5)
NATS_SIZE_BUCKETS = (256, 1024, 4096, 16384, 65536, 262144, 1048576)


@pytest.fixture
def metric_reader():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    import cio.core.metrics as production_metrics

    return reader, provider, production_metrics


def exported_metrics(reader):
    return {
        metric.name: metric
        for resource in reader.get_metrics_data().resource_metrics
        for scope in resource.scope_metrics
        for metric in scope.metrics
    }


def assert_exported_contract(reader, *, count=1):
    by_name = exported_metrics(reader)
    assert set(by_name) == {
        "petrosa_nats_message_size_bytes",
        "petrosa_nats_consumer_latency_seconds",
    }
    labels = {
        "environment": "production",
        "service": "petrosa-cio",
        "nats_subject_family": "production",
    }
    for name, bounds in (
        ("petrosa_nats_message_size_bytes", NATS_SIZE_BUCKETS),
        ("petrosa_nats_consumer_latency_seconds", NATS_LATENCY_BUCKETS),
    ):
        point = by_name[name].data.data_points[0]
        assert point.attributes == labels
        assert point.count == count
        assert point.explicit_bounds == bounds


@pytest.mark.asyncio
async def test_wrapped_callback_exports_success_metrics(metric_reader):
    reader, provider, production_metrics = metric_reader
    callback = AsyncMock(return_value="ok")
    wrapped = production_metrics.nats_metrics_callback(
        callback, environment="production", meter_provider=provider
    )
    msg = SimpleNamespace(subject="trade.intent.BTC", data=b"payload")

    assert await wrapped(msg) == "ok"
    callback.assert_awaited_once_with(msg)
    assert_exported_contract(reader)


@pytest.mark.asyncio
async def test_wrapped_callback_exports_latency_when_callback_raises(metric_reader):
    reader, provider, production_metrics = metric_reader
    callback = AsyncMock(side_effect=RuntimeError("boom"))
    wrapped = production_metrics.nats_metrics_callback(
        callback, environment="production", meter_provider=provider
    )

    with pytest.raises(RuntimeError):
        await wrapped(SimpleNamespace(subject="trade.intent.BTC", data=b"payload"))
    assert_exported_contract(reader)


@pytest.mark.asyncio
@pytest.mark.parametrize("subject", ["trade.intent.BTC", "qa.intent.BTC"])
async def test_wrapped_callback_uses_bounded_subject_family(metric_reader, subject):
    reader, provider, production_metrics = metric_reader
    callback = AsyncMock()
    await production_metrics.nats_metrics_callback(
        callback, environment="production", meter_provider=provider
    )(SimpleNamespace(subject=subject, data=b"payload"))
    metrics = exported_metrics(reader)
    point = metrics["petrosa_nats_message_size_bytes"].data.data_points[0]
    assert point.attributes["nats_subject_family"] == (
        "qa" if subject.startswith("qa.") else "production"
    )


def _subscription_client():
    nc = AsyncMock()
    nc.subscribe = AsyncMock(return_value=AsyncMock())
    return nc


@pytest.mark.asyncio
async def test_listener_start_captures_wrapped_callback(metric_reader, monkeypatch):
    reader, provider, _ = metric_reader
    from cio.core.listener import NATSListener

    listener = NATSListener(
        MagicMock(), MagicMock(), MagicMock(), MagicMock(), meter_provider=provider
    )
    nc = _subscription_client()
    listener.nc = nc
    monkeypatch.setenv("DEPLOYMENT_TIER", "production")
    await listener.start("trade.intent.*")
    cb = nc.subscribe.call_args.kwargs["cb"]
    listener._process_message = AsyncMock()
    await cb(SimpleNamespace(subject="trade.intent.BTC", data=b"payload"))
    assert_exported_contract(reader)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "factory, subject",
    [
        (
            lambda nc, provider: HeartbeatResponder(
                nc, None, "production", meter_provider=provider
            ),
            "cio.heartbeat",
        ),
        (
            lambda nc, provider: AlertsConsumer(
                nc, "production", MagicMock(is_configured=True), meter_provider=provider
            ),
            "alerts.cio",
        ),
        (
            lambda nc, provider: EvaluatorSubscriber(
                nc, environment="production", meter_provider=provider
            ),
            "evaluator.cio.verdict",
        ),
        (
            lambda nc, provider: ExecutionEventsConsumer(
                nc, "production", meter_provider=provider
            ),
            "execution.events.strategy",
        ),
    ],
)
async def test_component_start_captures_wrapped_callback(
    metric_reader, factory, subject
):
    reader, provider, _ = metric_reader
    nc = _subscription_client()
    component = factory(nc, provider)
    await component.start()
    cb = nc.subscribe.call_args.kwargs["cb"]
    if isinstance(component, HeartbeatResponder):
        msg = SimpleNamespace(subject=subject, data=b"{}", reply=None)
    elif isinstance(component, AlertsConsumer):
        msg = SimpleNamespace(subject=subject, data=b'{"message":"test"}', reply=None)
    elif isinstance(component, ExecutionEventsConsumer):
        msg = SimpleNamespace(
            subject=subject,
            data=b'{"event_type":"unknown"}',
            reply=None,
        )
    else:
        msg = SimpleNamespace(
            subject=subject, data=b'{"verdict":"healthy"}', reply=None
        )
    await cb(msg)
    assert_exported_contract(reader)


@pytest.mark.asyncio
async def test_health_evaluator_wraps_all_three_subscriptions(metric_reader):
    reader, provider, _ = metric_reader
    nc = _subscription_client()
    evaluator = CIOHealthEvaluator(
        nc, environment="production", meter_provider=provider
    )
    await evaluator.start()
    assert len(nc.subscribe.call_args_list) == 3
    for call in nc.subscribe.call_args_list:
        await call.kwargs["cb"](
            SimpleNamespace(subject="trade.events", data=b"{}", reply=None)
        )
    assert_exported_contract(reader, count=3)


def test_deployment_environment_is_allowlisted():
    with patch.dict("os.environ", {"DEPLOYMENT_TIER": "production"}):
        assert deployment_environment() == "production"
    with patch.dict("os.environ", {"DEPLOYMENT_TIER": "staging"}):
        with pytest.raises(RuntimeError):
            deployment_environment()


class _StopStartup(Exception):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", ["production", "qa"])
async def test_startup_uses_validated_deployment_tier(tier, monkeypatch):
    import cio.main as cio_main

    monkeypatch.setenv("DEPLOYMENT_TIER", tier)
    monkeypatch.setattr(
        cio_main,
        "_enforce_prompt_context_contract",
        MagicMock(side_effect=_StopStartup),
    )
    with pytest.raises(_StopStartup):
        await cio_main.main()
    assert cio_main.app.state.deployment_tier == tier


@pytest.mark.asyncio
@pytest.mark.parametrize("tier", [None, "staging"])
async def test_startup_fails_before_wiring_on_invalid_tier(tier, monkeypatch):
    import cio.main as cio_main

    if tier is None:
        monkeypatch.delenv("DEPLOYMENT_TIER", raising=False)
    else:
        monkeypatch.setenv("DEPLOYMENT_TIER", tier)
    contract = MagicMock()
    monkeypatch.setattr(cio_main, "_enforce_prompt_context_contract", contract)
    with pytest.raises(RuntimeError):
        await cio_main.main()
    contract.assert_not_called()
