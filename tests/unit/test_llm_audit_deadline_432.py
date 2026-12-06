"""petrosa-cio#432: every LLM call is clipped to the decision's remaining audit budget."""

import time
import types

import pytest
from litellm.exceptions import ServiceUnavailableError

from cio.apps.nurse import enforcer as enforcer_module
from cio.clients import llm_client as llm
from cio.clients.llm_client import LiteLLMClient, LLMBudgetExhausted
from cio.core.orchestrator import SEQUENTIAL_LLM_STAGES


class FakeClock:
    """Virtual time: each call and sleep advances it, nothing really waits."""

    def __init__(self):
        self.now = 1000.0
        self.timeouts = []

    def monotonic(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    c = FakeClock()
    monkeypatch.setattr(
        llm,
        "time",
        types.SimpleNamespace(
            monotonic=c.monotonic, perf_counter=time.perf_counter, time=time.time
        ),
    )
    monkeypatch.setattr(llm.asyncio, "sleep", c.sleep)
    monkeypatch.setenv("LLM_PRIMARY_ATTEMPTS_WITH_FALLBACK", "1")
    token = llm.AUDIT_DEADLINE.set(None)
    yield c
    llm.AUDIT_DEADLINE.reset(token)


def _install_calls(monkeypatch, clock, outcomes):
    """Each call takes its timeout (a timeout) or fails fast; ``outcomes`` says which."""

    async def fake(_module, *, call_timeout=None, **_kwargs):
        timeout = llm.LLM_CALL_TIMEOUT_SECONDS if call_timeout is None else call_timeout
        clock.timeouts.append(timeout)
        kind = outcomes.pop(0) if outcomes else "timeout"
        if kind == "overload":
            clock.now += 0.1
            raise ServiceUnavailableError("busy", "p", "m")
        if kind == "ok":
            clock.now += 0.1
            return object()
        clock.now += timeout
        raise TimeoutError

    monkeypatch.setattr(llm, "_acompletion_with_timeout", fake)


def _set_deadline(clock, seconds):
    llm.AUDIT_DEADLINE.set(clock.now + seconds)


def test_budgeted_timeout_without_deadline_is_unchanged(clock):
    assert llm._budgeted_timeout(7.0, leg="x") == 7.0


def test_budgeted_timeout_clips_to_time_left_minus_reserve(clock):
    _set_deadline(clock, 12.0)

    assert llm._budgeted_timeout(7.0, leg="x") == 7.0
    assert llm._budgeted_timeout(7.0, leg="x", reserve=7.0) == 5.0


def test_budgeted_timeout_skips_a_call_that_cannot_fit(clock):
    _set_deadline(clock, 0.5)

    with pytest.raises(LLMBudgetExhausted) as excinfo:
        llm._budgeted_timeout(7.0, leg="schema_fallback")

    assert "schema_fallback" in str(excinfo.value)


@pytest.mark.asyncio
async def test_later_stage_gets_shorter_timeouts(clock, monkeypatch):
    _install_calls(monkeypatch, clock, ["timeout", "timeout"])
    _set_deadline(clock, 20.0)
    client = LiteLLMClient()

    clock.now += 12.0  # stage 1 used most of the budget
    await client.complete("p", "s", {})

    assert clock.timeouts[0] == pytest.approx(1.0)  # 8 s left - 7 s fallback reserve
    assert clock.timeouts[1] <= 7.0
    assert clock.timeouts[0] < llm.LLM_CALL_TIMEOUT_SECONDS


@pytest.mark.asyncio
async def test_overload_retry_is_clipped_to_the_time_left(clock, monkeypatch):
    _install_calls(monkeypatch, clock, ["timeout", "overload"])
    _set_deadline(clock, 14.0)
    client = LiteLLMClient()

    raw = await client.complete("p", "s", {})

    assert raw.error
    assert len(clock.timeouts) == 3  # primary, fallback, overload retry
    assert clock.timeouts[2] < llm.LLM_CALL_TIMEOUT_SECONDS
    assert clock.now - 1000.0 <= 14.0


@pytest.mark.asyncio
async def test_schema_fallback_leg_is_skipped_when_it_cannot_fit(clock, monkeypatch):
    _install_calls(monkeypatch, clock, [])
    _set_deadline(clock, 0.5)

    assert await LiteLLMClient()._schema_fallback("p", "s", {}) is None
    assert clock.timeouts == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcomes",
    [
        ["timeout", "overload", "overload"],
        ["timeout", "overload", "timeout"],
        ["ok"],
    ],
)
async def test_no_path_exceeds_the_audit_timeout(clock, monkeypatch, outcomes):
    """Primary, fallback with overload retry, then the schema-fallback leg, for every stage."""
    _install_calls(monkeypatch, clock, [])
    _set_deadline(clock, enforcer_module.AUDIT_TIMEOUT_SECONDS)
    client = LiteLLMClient()

    for _ in range(SEQUENTIAL_LLM_STAGES):
        pending = list(outcomes)
        _install_calls(monkeypatch, clock, pending)
        await client.complete("p", "s", {})
        # the schema-fallback leg a schema-invalid answer would trigger
        _install_calls(monkeypatch, clock, ["overload", "timeout"])
        await client._schema_fallback("p", "s", {})

    assert clock.now - 1000.0 <= enforcer_module.AUDIT_TIMEOUT_SECONDS


@pytest.mark.asyncio
async def test_enforcer_sets_the_deadline_inside_the_decision(monkeypatch):
    seen = {}

    class Orchestrator:
        async def run(self, _context):
            seen["left"] = llm.AUDIT_DEADLINE.get() - time.monotonic()
            return enforcer_module.TIMEOUT_RETRY_RESULT

    await enforcer_module.NurseEnforcer(Orchestrator()).audit(
        type(
            "C",
            (),
            {
                "correlation_id": "c",
                "strategy_id": "s",
                "trigger_payload": {},
                "decision_id": "d",
            },
        )()
    )

    assert 0 < seen["left"] <= enforcer_module.AUDIT_TIMEOUT_SECONDS
    assert llm.AUDIT_DEADLINE.get() is None
