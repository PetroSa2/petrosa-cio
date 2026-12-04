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
