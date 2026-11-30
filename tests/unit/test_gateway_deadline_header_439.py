"""petrosa-cio#439: every LLM gateway call carries the caller's remaining budget."""

from __future__ import annotations

import pytest

from cio.clients import llm_client


@pytest.fixture(autouse=True)
def _via_gateway(monkeypatch):
    monkeypatch.setenv("LLM_VIA_GATEWAY", "true")


class _Recorder:
    def __init__(self):
        self.calls: list[dict] = []

    async def acompletion(self, **kwargs):
        self.calls.append(kwargs)
        return {"ok": True}


@pytest.mark.asyncio
async def test_the_call_budget_is_sent_as_the_gateway_deadline_header():
    module = _Recorder()
    await llm_client._acompletion_with_timeout(
        module, call_timeout=7.0, model="m", messages=[]
    )
    (call,) = module.calls
    assert call["extra_headers"] == {"x-petrosa-deadline-ms": "7000"}
    assert call["timeout"] == 7.0
    # review of #440: no SDK-level retries resending a stale deadline
    assert call["max_retries"] == 0


@pytest.mark.asyncio
async def test_the_fallback_leg_sends_its_own_budget_and_keeps_other_headers():
    module = _Recorder()
    await llm_client._acompletion_with_timeout(
        module,
        call_timeout=3.25,
        model="fallback",
        messages=[],
        extra_headers={"x-trace": "abc"},
    )
    (call,) = module.calls
    assert call["extra_headers"] == {
        "x-trace": "abc",
        "x-petrosa-deadline-ms": "3250",
    }


@pytest.mark.asyncio
async def test_the_default_budget_is_sent_when_no_timeout_is_given():
    module = _Recorder()
    await llm_client._acompletion_with_timeout(module, model="m", messages=[])
    (call,) = module.calls
    expected = str(int(llm_client.LLM_CALL_TIMEOUT_SECONDS * 1000))
    assert call["extra_headers"]["x-petrosa-deadline-ms"] == expected


@pytest.mark.asyncio
async def test_a_fractional_budget_is_sent_in_whole_milliseconds():
    module = _Recorder()
    await llm_client._acompletion_with_timeout(
        module, call_timeout=0.0004, model="m", messages=[]
    )
    (call,) = module.calls
    assert (
        call["extra_headers"]["x-petrosa-deadline-ms"] == "1"
    )  # never 0 (gateway ignores <= 0)


@pytest.mark.asyncio
async def test_the_direct_provider_path_is_unchanged(monkeypatch):
    """Review of #440: without LLM_VIA_GATEWAY no header and the SDK keeps its retries."""
    monkeypatch.setenv("LLM_VIA_GATEWAY", "false")
    module = _Recorder()
    await llm_client._acompletion_with_timeout(
        module, call_timeout=7.0, model="m", messages=[], extra_headers={"x-trace": "a"}
    )
    (call,) = module.calls
    assert call["extra_headers"] == {"x-trace": "a"}
    assert "max_retries" not in call
