"""No credential of an address reaches a trace span or a log line (petrosa-cio#541, #543).

Every credential here is made up.
"""

from __future__ import annotations

import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from cio.apps.nurse import enforcer
from cio.core import log_redaction
from cio.core.alerting.channels import OtelChannel
from cio.core.log_redaction import redact_url
from cio.core.router import OutputRouter
from cio.models import CRITICAL_FAILURE_RESULT, TriggerContext


@pytest.mark.parametrize(
    "password",
    [
        "ab'made-up",
        'ab"made-up',
        "ab<made-up",
        "ab>made-up",
        "ab<i>made-up",
        "a@b'made-up",
        "a'b@made-up",
        'a@b"c@made-up',
        "ab/made-up",
        "9/made-up",
        "a@b/made-up",
        "a/b@made-up",
        "a?b#made-up",
        "a://made-up",
        'ab",made-up',
        "made-up\\",
    ],
)
@pytest.mark.parametrize("user", ["", "user"])
@pytest.mark.parametrize(
    "around",
    [
        "{}",
        "Connected to {} at start, mail ops@example.com",
        '{{"url":"{}","mail":"a@b.c"}}',
        "{{'url': '{}', 'mail': 'a@b.c'}}",
        '{{\\"url\\":\\"{}\\",\\"mail\\":\\"a@b.c\\"}}',
        "<b>{}</b><i>a@b.c</i>",
        "<{}>,<a@b.c>",
        "URL('{}')",
    ],
)
def test_login_is_masked_up_to_its_end_and_no_further(
    password: str, user: str, around: str
) -> None:
    address = f"redis://{user}:{password}@redis:6379/0"
    assert redact_url(around.format(address)) == around.format(
        "redis://***@redis:6379/0"
    )


@pytest.mark.parametrize(
    "unchanged",
    [
        "http://petrosa-data-manager:80/api/v1/x?email=a@b.c",
        "http://petrosa-data-manager/users/a@b.c",
        "redis://redis:6379/0?client=a@b.c",
        "redis:\\/\\/redis:6379\\/0?client=a@b.c",
        "file:///tmp/a@b.c",
        '{"url":"http://svc:80/x","mail":"a@b.c"}',
        '{"url":"nats://nats:4222","mail":"a@b.c"}',
        "(http://svc:80) failed, http://svc:80: refused",
        "http://[::1]:80/x?mail=a@b.c",
        "redis://:6379/0",
        "http://svc/a:b?t=c:d",
        "https://svc.example.com",
        "set redis://<host> first, then mail a@b.c",
    ],
)
def test_text_without_a_login_is_unchanged(unchanged: str) -> None:
    assert redact_url(unchanged) == unchanged


@pytest.mark.parametrize(
    ("raw", "masked"),
    [
        (
            "nats://u:p'1@a:4222,nats://u:p'2@b:4222",
            "nats://***@a:4222,nats://***@b:4222",
        ),
        (
            '{"a":"redis://:p<1@a:1","b":"redis://:p/2@b:1"}',
            '{"a":"redis://***@a:1","b":"redis://***@b:1"}',
        ),
        ("http://u:made-up@svc/x?mail=a@b.c", "http://***@svc/x?mail=a@b.c"),
        ("http://:12/made-up@svc", "http://***@svc"),
        ("redis://:12',made-up@redis:6379", "redis://***@redis:6379"),
        ('redis://:12">made-up@redis:6379/0', "redis://***@redis:6379/0"),
        ("redis://:12</made-up@redis:6379", "redis://***@redis:6379"),
        ("nats://token/made-up@nats:4222", "nats://***@nats:4222"),
        ("redis:\\/\\/:made-up@redis:6379", "redis:\\/\\/***@redis:6379"),
        (r"nats://made\nup@h:4222", "nats://***@h:4222"),
        (r"redis://u:12\rest@h:1", "redis://***@h:1"),
        (r"redis://user:a@b\tmade-up@h", "redis://***@h"),
        (
            "http://svc:80/x?mail=a@b.c&url=nats://made-up@h:4222",
            "http://svc:80/x?mail=a@b.c&url=nats://***@h:4222",
        ),
        (
            "http://svc/users/a@b.c;nats://made-up@h:4222",
            "http://svc/users/a@b.c;nats://***@h:4222",
        ),
        (
            "http://svc/users/a@b.c|nats://made-up@h:4222",
            "http://svc/users/a@b.c|nats://***@h:4222",
        ),
        (
            "http://svc/users/a@b.c!ws://made-up@h",
            "http://svc/users/a@b.c!ws://***@h",
        ),
        ("nats://u:pw@a:1|nats://made-up@b:1", "nats://***@a:1|nats://***@b:1"),
        ("http://u:12/@=://tail@h", "http://u:12/@=://***@h"),
        ("no answer from redis://:made-u", "no answer from redis://***"),
        ("redis://user:made-u", "redis://***"),
        ('{"url":"redis://:made-u","n":1}', '{"url":"redis://***","n":1}'),
        (
            "Port could not be cast to integer value as 'made-up'",
            "Port could not be cast to integer value as ***",
        ),
        ("Invalid port: 'made-up'", "Invalid port: ***"),
    ],
)
def test_two_cut_escaped_and_repeated_addresses(raw: str, masked: str) -> None:
    assert redact_url(raw) == masked


@pytest.mark.parametrize(
    "line",
    [
        "redis://:x" + "\\" * 200_000 + "@",
        "http://u:x" + "@h/a" * 50_000,
        "redis://:x" + "a" * 200_000,
        '{"url":"redis://:made-up@redis:6379","mail":"a@b.c"},' * 3_800,
        "a" * 200_000 + "://@",
    ],
)
def test_long_line_takes_linear_time(line: str) -> None:
    def seconds() -> float:
        start = time.perf_counter()
        redact_url(line)
        return time.perf_counter() - start

    # About 0.07 s here; quadratic work would take minutes. Roomy for a busy test machine.
    assert min(seconds() for _ in range(3)) < 1


@pytest.fixture
def spans() -> Any:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with patch.object(enforcer, "tracer", provider.get_tracer("test")):
        yield SimpleNamespace(exporter=exporter, provider=provider)


async def _audit(step: Any, symbol: str = "BTCUSDT") -> Any:
    context = SimpleNamespace(
        correlation_id="nats://u:made-up@nats",
        decision_id="d-1",
        strategy_id="s-1",
        trigger_payload={"symbol": symbol},
    )
    nurse = enforcer.NurseEnforcer(SimpleNamespace(run=step))  # type: ignore[arg-type]
    return await nurse.audit(context)  # type: ignore[arg-type]


def _only_span(spans: Any) -> ReadableSpan:
    (span,) = spans.exporter.get_finished_spans()
    return span


class StoreError(Exception):
    """An error type of a library."""


@pytest.mark.asyncio
async def test_failed_step_puts_no_credential_on_its_span(spans: Any) -> None:
    # Out of the raising lines: a stack trace also shows the source text of those.
    first, second, third, last, note, symbol = (
        "redis://:made'up-1@redis:6379/0",
        "https://api.telegram.org/bot12:made-up-2/getMe",
        "https://x.example/?api_key=made-up-3",
        "no answer from nats://u:made/up-4@nats:4222",
        "tried redis://:made-up-5",
        "redis://:made-up-6@redis",
    )

    async def step(_: Any) -> None:
        cause = ValueError(second)
        cause.__context__ = KeyError(first)
        cause.__cause__ = ExceptionGroup("g", [OSError(third)])
        failure = StoreError(last)
        failure.add_note(note)
        raise failure from cause

    result = await _audit(step, symbol=symbol)
    span = _only_span(spans)
    assert "made" not in span.to_json()
    assert (span.attributes or {})["symbol"] == "redis://***@redis"
    assert (span.attributes or {})["correlation_id"] == "nats://***@nats"
    event = span.events[0].attributes or {}
    assert event["exception.type"] == f"{__name__}.StoreError"
    assert event["exception.message"] == "no answer from nats://***@nats:4222"
    trace = str(event["exception.stacktrace"])
    for shown in ("/bot***/getMe", "api_key=***", "tried redis://***\n"):
        assert shown in trace
    assert result.failure_cause == "StoreError"


@pytest.mark.asyncio
async def test_error_without_a_credential_is_recorded_as_it_is(spans: Any) -> None:
    failure = StoreError("no answer from http://svc:80/x?mail=a@b.c")

    async def step(_: Any) -> None:
        raise failure

    with patch.object(
        enforcer, "redact_exception", wraps=log_redaction.redact_exception
    ) as used:
        await _audit(step)
    assert used.call_args.args == (failure,)
    assert log_redaction.redact_exception(failure) is failure
    event = _only_span(spans).events[0].attributes or {}
    assert event["exception.type"] == f"{__name__}.StoreError"
    assert event["exception.message"] == str(failure)


@pytest.mark.asyncio
async def test_an_error_in_the_masking_leaves_the_result(spans: Any) -> None:
    async def step(_: Any) -> None:
        raise StoreError("redis://:made-up@redis:6379/0")

    with patch.object(
        log_redaction, "_redact_exception", side_effect=RuntimeError("broken")
    ):
        result = await _audit(step)
    assert result == CRITICAL_FAILURE_RESULT.model_copy(
        update={"failure_cause": "StoreError"}
    )
    span = _only_span(spans)
    assert "made-up" not in span.to_json()
    event = span.events[0].attributes or {}
    assert (
        event["exception.message"]
        == "StoreError withheld, masking failed: RuntimeError"
    )


@pytest.mark.asyncio
async def test_alert_span_is_masked(spans: Any) -> None:
    channel = OtelChannel()
    message = "Store down: redis://:made'up@redis:6379/0"
    context = {
        "alert_type": "redis://:made-up@redis",
        "error": OSError("http://u:made-up@svc/x"),
        "latency_ms": 5,
    }
    with patch.object(channel, "tracer", spans.provider.get_tracer("test")):
        assert await channel.send(message, context) is True
    span = _only_span(spans)
    assert "made" not in span.to_json()
    attributes = span.attributes or {}
    assert attributes["alert.message"] == "Store down: redis://***@redis:6379/0"
    assert span.status.description == attributes["alert.message"]
    assert attributes["alert.context.error"] == "http://***@svc/x"
    assert attributes["alert.context.latency_ms"] == "5"


@pytest.mark.asyncio
async def test_decision_on_the_current_span_is_masked(spans: Any) -> None:
    context = MagicMock(spec=TriggerContext)
    context.decision_id = "d-1"
    context.strategy_id = "redis://:made-up@redis"
    context.correlation_id = "nats://u:made-up@nats"
    context.trigger_payload = {"symbol": "http://u:made-up@svc/x"}
    router = OutputRouter(nats_client=AsyncMock(), vector_client=AsyncMock())
    with spans.provider.get_tracer("test").start_as_current_span("route"):
        await router.route(context, CRITICAL_FAILURE_RESULT.model_copy())
    attributes = _only_span(spans).attributes or {}
    assert attributes["decision.strategy_id"] == "redis://***@redis"
    assert attributes["decision.correlation_id"] == "nats://***@nats"
    assert attributes["decision.symbol"] == "http://***@svc/x"
