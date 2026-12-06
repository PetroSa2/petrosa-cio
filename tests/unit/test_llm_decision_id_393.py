"""petrosa-cio#393: every gateway LLM call made during a decision carries its decision_id."""

import asyncio
from types import SimpleNamespace

import pytest

from cio.apps.nurse.enforcer import NurseEnforcer
from cio.clients import llm_client as llm


class FakeLitellm:
    def __init__(self):
        self.calls = []

    async def acompletion(self, **kwargs):
        self.calls.append(kwargs)
        return object()


def _context():
    return SimpleNamespace(decision_id="0123abcd" * 4)


@pytest.fixture
def gateway(monkeypatch):
    monkeypatch.setenv("LLM_VIA_GATEWAY", "true")


def test_every_call_in_a_decision_carries_the_decision_id(gateway):
    fake = FakeLitellm()

    class Orchestrator:
        async def run(self, context):
            # Primary, schema-fallback style and fallback legs all go through the wrapper;
            # one carries its own extra_body to prove it is merged, not replaced.
            await llm._acompletion_with_timeout(fake, model="a")
            await llm._acompletion_with_timeout(
                fake, model="b", extra_body={"x": 1, "metadata": {"k": "v"}}
            )
            await llm._fallback_completion_with_timeout(fake, model="c")
            return SimpleNamespace(action="x")

    context = _context()
    asyncio.run(NurseEnforcer(Orchestrator())._run_within_budget(context))

    assert len(fake.calls) == 3
    for call in fake.calls:
        assert call["extra_body"]["metadata"]["decision_id"] == context.decision_id
    assert fake.calls[1]["extra_body"]["x"] == 1
    assert fake.calls[1]["extra_body"]["metadata"]["k"] == "v"


def test_decision_id_matches_the_decision_record_id(gateway):
    # The router writes DecisionRecord/audit rows from context.decision_id (cio/core/router.py).
    fake = FakeLitellm()
    context = _context()

    class Orchestrator:
        async def run(self, ctx):
            await llm._acompletion_with_timeout(fake, model="a")
            return ctx.decision_id

    record_id = asyncio.run(NurseEnforcer(Orchestrator())._run_within_budget(context))
    assert fake.calls[0]["extra_body"]["metadata"]["decision_id"] == record_id


def test_call_outside_a_decision_sends_no_metadata(gateway):
    fake = FakeLitellm()
    asyncio.run(llm._acompletion_with_timeout(fake, model="a"))
    assert "extra_body" not in fake.calls[0]


def test_direct_provider_path_sends_no_metadata(monkeypatch):
    monkeypatch.setenv("LLM_VIA_GATEWAY", "false")
    fake = FakeLitellm()

    async def go():
        llm.DECISION_ID.set("d1")
        await llm._acompletion_with_timeout(fake, model="a")

    asyncio.run(go())
    assert "extra_body" not in fake.calls[0]
