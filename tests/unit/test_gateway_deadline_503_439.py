"""petrosa-cio#439: a gateway 503 for a passed deadline is a timeout and is never retried."""

from __future__ import annotations

from unittest.mock import patch

import httpx
import litellm
import pytest

from cio.clients import llm_client as mod
from cio.clients.llm_client import LiteLLMClient

ENV = {
    "LLM_MODEL": "primary-model",
    "LLM_FALLBACK_MODEL": "fallback-model",
    "LLM_PRIMARY_ATTEMPTS_WITH_FALLBACK": "3",
}
CODES = ["deadline_unmeetable", "queue_expired"]


def _unavailable(code: str) -> Exception:
    return litellm.exceptions.ServiceUnavailableError(
        message=f'{{"error": "{code}"}}',
        llm_provider="openai",
        model="m",
        response=httpx.Response(
            503,
            json={"error": code},
            request=httpx.Request("POST", "http://gateway/v1"),
        ),
    )


async def _run(monkeypatch, via_gateway: str, error: Exception, fail_fallback=False):
    monkeypatch.setattr(mod, "LLM_RETRY_MAX_BACKOFF_SECONDS", 0)
    monkeypatch.setattr(mod, "FALLBACK_OVERLOAD_RETRY_DELAY_SECONDS", 0)
    monkeypatch.setenv("LLM_VIA_GATEWAY", via_gateway)
    client = LiteLLMClient()
    calls: list[str] = []

    async def acompletion(**kwargs):
        calls.append(kwargs["model"])
        if kwargs["model"].endswith("primary-model") or fail_fallback:
            raise error
        return {"fallback": True}

    with (
        patch.dict("os.environ", ENV),
        patch.object(litellm, "acompletion", acompletion),
        patch.object(
            client, "_process_response", side_effect=lambda p, r, ms: ("ok", r)
        ),
    ):
        result = await client.complete("p", "s", {})
    return result, calls


@pytest.mark.asyncio
@pytest.mark.parametrize("code", CODES)
async def test_deadline_503_primary_is_not_retried(monkeypatch, code):
    result, calls = await _run(monkeypatch, "true", _unavailable(code))
    primary = [c for c in calls if c.endswith("primary-model")]
    assert len(primary) == 1
    assert result == ("ok", {"fallback": True})


@pytest.mark.asyncio
@pytest.mark.parametrize("code", CODES)
async def test_deadline_503_fallback_is_not_retried(monkeypatch, code):
    result, calls = await _run(
        monkeypatch, "true", _unavailable(code), fail_fallback=True
    )
    assert len([c for c in calls if c.endswith("fallback-model")]) == 1
    assert result.error and "error_class=timeout" in result.error


@pytest.mark.asyncio
async def test_other_503_primary_is_still_retried(monkeypatch):
    _, calls = await _run(monkeypatch, "true", _unavailable("queue_full"))
    assert len([c for c in calls if c.endswith("primary-model")]) > 1


@pytest.mark.asyncio
async def test_flag_off_deadline_503_is_still_retried(monkeypatch):
    _, calls = await _run(monkeypatch, "false", _unavailable("queue_expired"))
    assert len([c for c in calls if c.endswith("primary-model")]) > 1


@pytest.mark.parametrize("code", CODES)
def test_deadline_503_classified_as_timeout(monkeypatch, code):
    monkeypatch.setenv("LLM_VIA_GATEWAY", "true")
    assert mod._classify_transport_error(_unavailable(code), 503) == "timeout"
    assert mod._classify_transport_error(_unavailable("queue_full"), 503) == "transient"
