"""petrosa-cio#393: gateway throttle answers fail deterministically, no fallback."""

from __future__ import annotations

import pathlib
import re
from unittest.mock import AsyncMock, patch

import httpx
import litellm
import pytest

from cio.clients import llm_client as mod
from cio.clients.llm_client import LiteLLMClient

ENV = {"LLM_MODEL": "primary-model", "LLM_FALLBACK_MODEL": "fallback-model"}


def _response(status: int, body: dict | None = None) -> httpx.Response:
    return httpx.Response(
        status, json=body or {}, request=httpx.Request("POST", "http://gateway/v1")
    )


def _rate_limit() -> Exception:
    return litellm.exceptions.RateLimitError(
        message="throttled", llm_provider="openai", model="m", response=_response(429)
    )


def _unavailable(code: str) -> Exception:
    return litellm.exceptions.ServiceUnavailableError(
        message=f'{{"error": "{code}"}}',
        llm_provider="openai",
        model="m",
        response=_response(503, {"error": code}),
    )


async def _run(monkeypatch, via_gateway: str | None, error: Exception):
    monkeypatch.setattr(mod, "LLM_RETRY_MAX_BACKOFF_SECONDS", 0)
    monkeypatch.setattr(mod, "FALLBACK_OVERLOAD_RETRY_DELAY_SECONDS", 0)
    if via_gateway is None:
        monkeypatch.delenv("LLM_VIA_GATEWAY", raising=False)
    else:
        monkeypatch.setenv("LLM_VIA_GATEWAY", via_gateway)
    client = LiteLLMClient()
    fallback = AsyncMock(return_value={"fallback": True})
    calls: list[str] = []

    async def acompletion(**kwargs):
        calls.append(kwargs["model"])
        if kwargs["model"].endswith("primary-model"):
            raise error
        return await fallback()

    with (
        patch.dict("os.environ", ENV),
        patch.object(litellm, "acompletion", acompletion),
        patch.object(
            client, "_process_response", side_effect=lambda p, r, ms: ("ok", r)
        ),
        patch.object(mod, "_record_llm_call") as record,
    ):
        result = await client.complete("p", "s", {})
    return client, result, fallback, calls, record


@pytest.mark.asyncio
async def test_429_returns_failure_and_skips_the_fallback(monkeypatch):
    client, result, fallback, calls, record = await _run(
        monkeypatch, "true", _rate_limit()
    )
    assert result.error and "account_throttled" in result.error
    assert fallback.await_count == 0
    assert not any(c.endswith("fallback-model") for c in calls)
    record.assert_any_call("primary", "account_throttled")
    # one failure, as a failed fallback would have counted today
    assert client._failure_count == 1


@pytest.mark.asyncio
async def test_503_account_throttled_returns_failure_and_skips_the_fallback(
    monkeypatch,
):
    _, result, fallback, _, record = await _run(
        monkeypatch, "true", _unavailable("account_throttled")
    )
    assert result.error and "account_throttled" in result.error
    assert fallback.await_count == 0
    record.assert_any_call("primary", "account_throttled")


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["queue_full", "deadline_unmeetable", "queue_expired"])
async def test_other_503_codes_still_reach_the_fallback(monkeypatch, code):
    _, result, fallback, _, record = await _run(monkeypatch, "true", _unavailable(code))
    assert fallback.await_count == 1
    assert result == ("ok", {"fallback": True})
    assert ("primary", "account_throttled") not in [
        c.args for c in record.call_args_list
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [None, "false"])
async def test_flag_off_throttle_still_reaches_the_fallback(monkeypatch, flag):
    _, result, fallback, _, record = await _run(monkeypatch, flag, _rate_limit())
    assert fallback.await_count == 1
    assert result == ("ok", {"fallback": True})
    assert ("primary", "account_throttled") not in [
        c.args for c in record.call_args_list
    ]


def test_throttle_detection_ignores_other_statuses():
    assert mod._is_gateway_throttle(_rate_limit())
    assert mod._is_gateway_throttle(_unavailable("account_throttled"))
    assert not mod._is_gateway_throttle(_unavailable("queue_full"))
    assert not mod._is_gateway_throttle(ValueError("account_throttled"))


def test_no_provider_base_url_or_key_name_in_cio_source():
    """Provider endpoints and key names come from env-driven config, never code."""
    root = pathlib.Path(mod.__file__).resolve().parents[1]
    pattern = re.compile(
        r"integrate\.api\.nvidia\.com|NVIDIA_API_KEY|NVIDIA_NIM_API_KEY"
    )
    offenders = [
        str(path.relative_to(root))
        for path in root.rglob("*.py")
        if pattern.search(path.read_text(encoding="utf-8"))
    ]
    assert offenders == []
