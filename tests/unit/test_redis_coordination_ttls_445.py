"""petrosa-cio#445: CIO Redis keys are ephemeral coordination keys and keep their TTLs.

The key families, owners and TTLs are listed in docs/REDIS_KEYS.md. Other families are
asserted next to their code: cio:auto_resume:lock (test_auto_resume.py), cio:freeze and
cio:context_healthy_streak (test_context_gate.py), strategy: (test_orchestrator_persona_concurrency.py),
cio:freeze and the validation-error freeze (test_router_rest.py).
"""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from cio.core.arbiter import SignalArbiter
from cio.core.cache import AsyncRedisCache

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.asyncio
async def test_arbiter_dedup_and_bias_keys_carry_their_ttls():
    cache = MagicMock()
    cache.get_strict = AsyncMock(return_value=None)
    cache.set = AsyncMock()

    allowed, _ = await SignalArbiter(cache).check("BTCUSDT", "buy", 0.9, "s", "cid")

    assert allowed is True
    ttls = {c.args[0]: c.kwargs["ttl"] for c in cache.set.call_args_list}
    assert ttls["arbiter:dedup:BTCUSDT:buy"] == 60
    assert ttls["arbiter:bias:BTCUSDT"] == 300


def test_cio_has_no_durable_redis_state_access():
    """Guard: no TTL-less hash API, and no legacy auto-resume registry read at startup."""
    hash_methods = {"hget", "hset", "hdel", "hgetall"}
    assert not hash_methods & set(dir(AsyncRedisCache))
    main_source = (ROOT / "cio" / "main.py").read_text()
    assert "cio:auto_resume:registry" not in main_source
    assert "migrate_redis_registry" not in main_source


def test_redis_key_doc_lists_every_key_family_with_its_ttl():
    doc = (ROOT / "docs" / "REDIS_KEYS.md").read_text()
    for needle in (
        "arbiter:dedup:",
        "60s",
        "arbiter:bias:",
        "300s",
        "cio:auto_resume:lock:",
        "120s",
        "cio:freeze:",
        "1800s",
        "cio:context_healthy_streak:",
        "strategy:",
        "900s",
    ):
        assert needle in doc
    # The regime comes from data-manager (cio#394); the regime: cache family no longer exists.
    assert "regime:{" not in doc
