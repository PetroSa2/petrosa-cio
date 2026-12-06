from unittest.mock import AsyncMock

import pytest

from cio.core.cache import AsyncRedisCache


@pytest.mark.asyncio
async def test_set_if_absent_is_forwarded():
    redis = AsyncMock()
    redis.set.return_value = "OK"
    cache = AsyncRedisCache(redis)

    assert await cache.set_if_absent("key", "value", 120) is True
    redis.set.assert_awaited_once_with("key", "value", ex=120, nx=True)


@pytest.mark.asyncio
async def test_set_if_absent_fails_closed():
    redis = AsyncMock()
    redis.set.side_effect = RuntimeError("down")
    cache = AsyncRedisCache(redis)

    assert await cache.set_if_absent("key", "value", 120) is False


def _redis_histogram(monkeypatch):
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    import cio.core.metrics as m

    reader = InMemoryMetricReader()
    hist = (
        MeterProvider(metric_readers=[reader])
        .get_meter("cio")
        .create_histogram(
            m.PETROSA_CIO_REDIS_OPERATION_NAME,
            unit="s",
            explicit_bucket_boundaries_advisory=m.REDIS_LATENCY_BUCKETS,
        )
    )
    monkeypatch.setattr(m, "PETROSA_CIO_REDIS_OPERATION_SECONDS", hist)
    return reader


def _points(reader):
    data = reader.get_metrics_data()
    return [
        p
        for r in data.resource_metrics
        for s in r.scope_metrics
        for metric in s.metrics
        for p in metric.data.data_points
    ]


def test_redis_operation_family_maps_unknown_to_other():
    from cio.core.metrics import REDIS_OPERATION_FAMILIES, redis_operation_family

    assert redis_operation_family("get") == "read"
    assert redis_operation_family("set") == "write"
    assert redis_operation_family("delete") == "delete"
    assert redis_operation_family("expire") == "expire"
    assert redis_operation_family("KEYS user:*") == "other"
    assert redis_operation_family("ping") in REDIS_OPERATION_FAMILIES


def test_redis_latency_buckets_are_pinned():
    from cio.core.metrics import REDIS_LATENCY_BUCKETS

    assert REDIS_LATENCY_BUCKETS == (
        0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025,
        0.05, 0.1, 0.25, 0.5, 1, 2.5,
    )  # fmt: skip


@pytest.mark.asyncio
async def test_cache_calls_record_bounded_labels_even_on_error(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_TIER", "qa")
    reader = _redis_histogram(monkeypatch)
    redis = AsyncMock()
    redis.get.return_value = b"v"
    cache = AsyncRedisCache(redis)

    assert await cache.get("secret-key") == "v"
    assert await cache.get_strict("secret-key") == "v"
    await cache.set("secret-key", "secret-value")
    await cache.delete("secret-key")
    redis.set.side_effect = RuntimeError("down")
    assert await cache.set_if_absent("secret-key", "x", 5) is False

    points = _points(reader)
    seen = {
        (p.attributes["operation_family"], p.attributes["environment"]): p
        for p in points
    }
    assert set(seen) == {("read", "qa"), ("write", "qa"), ("delete", "qa")}
    assert seen[("read", "qa")].count == 2
    assert seen[("write", "qa")].count == 2
    for p in points:
        assert set(p.attributes) == {"operation_family", "environment"}
        assert tuple(p.explicit_bounds) == (
            0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025,
            0.05, 0.1, 0.25, 0.5, 1, 2.5,
        )  # fmt: skip


@pytest.mark.asyncio
async def test_unknown_environment_is_bounded(monkeypatch):
    monkeypatch.setenv("DEPLOYMENT_TIER", "dev-secret-name")
    reader = _redis_histogram(monkeypatch)
    redis = AsyncMock()
    redis.get.return_value = None
    await AsyncRedisCache(redis).get("k")
    assert _points(reader)[0].attributes["environment"] == "unknown"
