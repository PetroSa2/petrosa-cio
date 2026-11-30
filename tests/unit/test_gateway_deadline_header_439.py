"""petrosa-cio#439: every LLM gateway call carries the caller's remaining budget."""

from __future__ import annotations

import pytest

from cio.clients import llm_client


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
