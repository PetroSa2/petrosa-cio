"""No credential in a request address reaches a CIO log output (petrosa-cio#534).

A fresh interpreter imports ``cio.main`` (the real logging set-up), attaches the real OTLP log handler with an
in-memory exporter, and logs each case with its own made-up credential.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
CASES = (
    "http_client_info_line",
    "send_error_argument",
    "encoded_path",
    "query_parameter",
    "url_object",
    "userinfo",
    "percent_r_argument",
    "traceback",
    "chained_traceback",
    "exception_note",
    "extra_text",
    "extra_object",
    "extra_nested",
    "bad_format_string",
    "stack_text",
    "thread_crash",
    "process_crash",
    "cleanup_error",
    "password_with_at",
)


def fake(case: str) -> str:
    return f"made-up-{case}"


def address(case: str) -> str:
    return f"https://api.telegram.org/bot123456:{fake(case)}/sendMessage"


def _emit_every_case(exported_to: str) -> None:
    """Runs in the child process."""
    import httpx
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import (
        InMemoryLogRecordExporter,
        SimpleLogRecordProcessor,
    )
    from petrosa_otel import attach_logging_handler
    from petrosa_otel.logging_handlers import set_logger_provider

    import cio.main  # noqa: F401 - the set-up under test
    from cio.core.alerting.telegram_channel import TelegramChannel
    from cio.core.alerts_consumer import AlertsConsumer

    log = logging.getLogger("cio.test.addresses")
    log.info("text handler: %s", httpx.URL(address("url_object")))  # before OTLP

    exporter: Any = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    set_logger_provider(provider)
    assert attach_logging_handler(use_json_format=True)

    async def respond(_self: Any, request: httpx.Request) -> httpx.Response:
        if "send_error" in str(request.url):
            raise httpx.ConnectError(f"cannot reach {request.url}")
        return httpx.Response(200, request=request)

    transport: Any = httpx.AsyncHTTPTransport
    transport.handle_async_request = respond

    class Nats:
        async def subscribe(self, *_args: Any, **_kwargs: Any) -> None:
            return None

    async def http_cases() -> None:
        sender = TelegramChannel(f"123456:{fake('http_client_info_line')}", "1")
        consumer: Any = AlertsConsumer(Nats(), "qa", telegram=sender)  # type: ignore[arg-type]
        await consumer.start()
        await consumer._handle_message(SimpleNamespace(subject="alerts.x", data=b"{}"))
        await TelegramChannel(f"123456:{fake('send_error_argument')}", "1").send("x")
        async with httpx.AsyncClient() as client:
            await client.get(
                "https://llm.example/v1", params={"key": fake("query_parameter")}
            )

    asyncio.run(http_cases())

    log.info("POST /bot123456%%3A%s/sendMessage", fake("encoded_path"))
    log.info("url %s", httpx.URL(address("url_object")))
    log.info("url %s", f"https://user:{fake('userinfo')}@host.example/x")
    log.info("url %s", f"redis://:start@{fake('password_with_at')}@redis:6379/0")
    log.info("failed: %r", ValueError(address("percent_r_argument")))
    try:
        raise httpx.ConnectError(address("traceback"))
    except httpx.ConnectError:
        log.exception("request failed")
    try:
        try:
            raise OSError(address("chained_traceback"))
        except OSError as cause:
            raise RuntimeError("outer") from cause
    except RuntimeError:
        log.exception("request failed")
    noted = ValueError("noted")
    noted.add_note(address("exception_note"))
    log.error("request failed", exc_info=noted)
    log.error("x", extra={"error": address("extra_text")})
    log.error("x", extra={"error": ValueError(address("extra_object"))})
    log.error("x", extra={"ctx": {"urls": [address("extra_nested")]}, "count": 3})
    try:
        log.error("one %s two %s", address("bad_format_string"))
    except TypeError:  # the OTLP handler raises on it when the record is not masked
        pass
    record = log.makeRecord(
        log.name,
        logging.ERROR,
        "f",
        1,
        "stack",
        (),
        None,
        sinfo=address("stack_text"),
    )
    logging.getLogger().handlers[0].setFormatter(logging.Formatter("%(message)s"))
    log.handle(record)

    def crash(case: str) -> None:
        raise RuntimeError(address(case))

    class Cleanup:
        def __del__(self) -> None:
            crash("cleanup_error")

    Cleanup()

    thread = threading.Thread(target=crash, args=("thread_crash",))
    thread.start()
    thread.join()

    Path(exported_to).write_text(
        json.dumps(
            [
                {
                    "body": str(item.log_record.body),
                    "attributes": {
                        k: str(v) for k, v in (item.log_record.attributes or {}).items()
                    },
                }
                for item in exporter.get_finished_logs()
            ]
        )
    )
    crash("process_crash")


@pytest.fixture(scope="module")
def outputs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, str]:
    exported = tmp_path_factory.mktemp("otlp") / "records.json"
    run = subprocess.run(
        [sys.executable, __file__, str(exported)],
        cwd=ROOT,
        env={
            **os.environ,
            "PYTHONPATH": str(ROOT),
            "LLM_PROVIDER": "mock",
            "VECTOR_PROVIDER": "mock",
            "OTEL_NO_AUTO_INIT": "1",
            "OTEL_SDK_DISABLED": "false",
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert exported.exists(), run.stderr[-2000:]
    return {"console": run.stdout + run.stderr, "otlp": exported.read_text()}


@pytest.mark.parametrize("case", CASES)
def test_credential_reaches_no_output(outputs: dict[str, str], case: str) -> None:
    leaking = [name for name, text in outputs.items() if fake(case) in text]
    assert leaking == []


def test_masked_lines_still_say_what_happened(outputs: dict[str, str]) -> None:
    masked = "https://api.telegram.org/bot***/sendMessage"
    for text in outputs.values():
        assert f"HTTP Request: POST {masked}" in text
        assert f"telegram_send_error exc=cannot reach {masked}" in text
        assert "https://llm.example/v1?key=***" in text
        assert "https://user" not in text and "https://***@host.example/x" in text
    console = outputs["console"]
    assert f"httpx.ConnectError: {masked}" in console
    assert f"OSError: {masked}" in console and "RuntimeError: outer" in console
    assert "withheld" not in console


def test_otlp_export_keeps_type_message_and_stack(outputs: dict[str, str]) -> None:
    records = json.loads(outputs["otlp"])
    errors = [r["attributes"] for r in records if "exception.type" in r["attributes"]]
    connect = next(a for a in errors if a["exception.type"] == "ConnectError")
    assert connect["exception.message"].endswith("/bot***/sendMessage")
    assert "in _emit_every_case" in connect["exception.stacktrace"]
    assert any(r["attributes"].get("count") == "3" for r in records)


def test_lines_operators_search_for_still_come_out(outputs: dict[str, str]) -> None:
    for text in outputs.values():
        assert "alerts_consumer_started subject=alerts.>" in text
        assert "alerts_consumer.forwarded subject=alerts.x" in text


@pytest.fixture
def factory() -> Any:
    from cio.core import log_redaction

    original = logging.getLogRecordFactory()
    log_redaction.install_log_redaction()
    yield logging.getLogRecordFactory()
    logging.setLogRecordFactory(original)


def _record(factory: Any, msg: Any, args: Any, exc_info: Any = None) -> Any:
    return factory("n", logging.INFO, "f", 1, msg, args, exc_info)


def test_record_without_a_credential_is_untouched(factory: Any) -> None:
    error = ValueError("GET http://data-manager/api/v1/bot-x?symbol=BTCUSDT&limit=5")
    record = _record(factory, "%s %d", (error, 5), (ValueError, error, None))
    assert record.args == (error, 5)
    assert record.exc_info[1] is error


def test_masking_error_withholds_the_line_and_never_raises(factory: Any) -> None:
    class Broken:
        def __str__(self) -> str:
            raise RuntimeError(address("x"))

        __repr__ = __str__

    error = ValueError(address("x"))
    record = factory(
        "n",
        logging.INFO,
        "f",
        1,
        "%s",
        (Broken(),),
        (ValueError, error, None),
        sinfo=address("x"),
    )
    assert record.getMessage() == "log record withheld, masking failed: RuntimeError"
    assert record.exc_info is None and record.stack_info is None

    logger = logging.getLogger("cio.test.broken")
    extra = {"broken": Broken()}
    made: Any = logger.makeRecord(
        "n", logging.ERROR, "f", 1, "x", (), None, None, extra
    )
    assert made.broken == "***"


@pytest.mark.parametrize(
    "query",
    [
        "access_token=made-up",
        "API_KEY=made-up",
        "X-Amz-Signature=made-up",
        "sig=made-up",
        "auth=made-up",
        "authorization=made-up",
        "client_secret=made-up",
        "password=made-up",
        "passwd=made-up",
        "pass=made-up",
        "pwd=made-up",
        "X-Amz-Credential=made-up",
    ],
)
def test_credential_named_query_parameters(query: str) -> None:
    from cio.core.log_redaction import redact_url

    name = query.split("=")[0]
    masked = redact_url(f"GET https://x.example/a?limit=5&{query}&symbol=BTCUSDT")
    assert masked == f"GET https://x.example/a?limit=5&{name}=***&symbol=BTCUSDT"


def test_chat_service_file_address() -> None:
    from cio.core.log_redaction import redact_url

    address_of_file = "https://API.telegram.org/file/botmade-up/photos/1.jpg"
    assert (
        redact_url(address_of_file)
        == "https://API.telegram.org/file/bot***/photos/1.jpg"
    )


if __name__ == "__main__":
    _emit_every_case(sys.argv[1])
