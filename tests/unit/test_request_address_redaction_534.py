"""No credential in a request address reaches a CIO log output (petrosa-cio#534).

A fresh interpreter imports ``cio.main`` (the real logging set-up), attaches the real OTLP log handler with an
in-memory exporter, and logs each case with its own made-up credential. The same cases also run inside the test
process, with its logging state put back afterwards.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import io
import json
import logging
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHILD_ENV = {
    "LLM_PROVIDER": "mock",
    "VECTOR_PROVIDER": "mock",
    "OTEL_NO_AUTO_INIT": "1",
    "OTEL_SDK_DISABLED": "false",
}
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
            # not a connection error: that one is tried again and logged by its type only
            raise httpx.DecodingError(f"cannot reach {request.url}")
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

    loop = (
        asyncio.new_event_loop()
    )  # asyncio.run would drop the event loop of other tests
    loop.run_until_complete(http_cases())
    loop.close()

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


def _run_in_child(exported: Path) -> str:
    run = subprocess.run(
        [sys.executable, __file__, str(exported)],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT), **CHILD_ENV},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert exported.exists(), run.stderr[-2000:]
    return run.stdout + run.stderr


@contextlib.contextmanager
def _logging_state_put_back() -> Iterator[None]:
    import httpx
    from petrosa_otel import logging_handlers

    root = logging.getLogger()
    handlers = root.handlers[:]
    levels = [(log, log.level) for log in (root, logging.getLogger("httpx"))]
    factory = logging.getLogRecordFactory()
    with pytest.MonkeyPatch.context() as patch:
        for owner, name in (
            (sys, "excepthook"),
            (sys, "unraisablehook"),
            (threading, "excepthook"),
            (logging.Logger, "makeRecord"),
            (httpx.AsyncHTTPTransport, "handle_async_request"),
            (logging_handlers, "_global_logger_provider"),
            (logging_handlers, "_otlp_logging_handler"),
        ):
            patch.setattr(owner, name, getattr(owner, name))
        for name, value in CHILD_ENV.items():
            patch.setenv(name, value)
        try:
            yield
        finally:
            root.handlers[:] = handlers
            for log, level in levels:
                log.setLevel(level)
            logging.setLogRecordFactory(factory)


def _run_here(exported: Path) -> str:
    console = io.StringIO()
    with _logging_state_put_back(), contextlib.redirect_stderr(console):
        import cio.main  # noqa: F401
        from cio.core.log_redaction import install_log_redaction

        root = logging.getLogger()
        root.handlers[:] = [logging.StreamHandler(console)]
        root.setLevel(logging.INFO)
        # The LLM library sets WARNING when an earlier test imports it; the child starts without that.
        logging.getLogger("httpx").setLevel(logging.NOTSET)
        install_log_redaction()
        try:
            _emit_every_case(str(exported))
        except RuntimeError as crash:  # the interpreter would hand it to the hook
            sys.excepthook(type(crash), crash, crash.__traceback__)
        gc.collect()
    return console.getvalue()


@pytest.fixture(scope="module", params=[_run_in_child, _run_here])
def outputs(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> dict[str, str]:
    exported = tmp_path_factory.mktemp("otlp") / "records.json"
    return {"console": request.param(exported), "otlp": exported.read_text()}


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
def factory() -> Iterator[Any]:
    from cio.core.log_redaction import install_log_redaction

    with _logging_state_put_back():
        install_log_redaction()
        yield logging.getLogRecordFactory()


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


def _masked_error(factory: Any, error: BaseException) -> str:
    record = _record(factory, "failed", (), (type(error), error, error.__traceback__))
    return logging.Formatter("%(message)s").format(record)


def test_inner_errors_of_a_group_stay_readable_and_masked(factory: Any) -> None:
    inner = ExceptionGroup("inner", [ConnectionError(address("group"))])
    error = ExceptionGroup(
        f"many at {address('group')}", [ValueError("first real reason"), inner]
    )
    error.add_note(address("group"))
    text = _masked_error(factory, error)
    assert fake("group") not in text
    assert "ExceptionGroup: many at https://api.telegram.org/bot***/sendMessage" in text
    assert "ValueError: first real reason" in text
    assert "ExceptionGroup: inner (1 sub-exception)" in text
    assert "ConnectionError: https://api.telegram.org/bot***/sendMessage" in text


@pytest.mark.parametrize(
    ("argument", "shown"),
    [
        (address("x"), "https://api.telegram.org/bot***/sendMessage"),
        ("no secret", "no secret"),
    ],
)
def test_message_is_kept_when_only_the_exception_cannot_be_masked(
    factory: Any, argument: str, shown: str
) -> None:
    class Unprintable(Exception):
        def __str__(self) -> str:
            raise RuntimeError(address("x"))

    error = Unprintable()
    error.__cause__ = ValueError(address("x"))
    record = _record(factory, "100%% of %s", (argument,), (Unprintable, error, None))
    assert record.getMessage() == (
        f"100% of {shown} [exception withheld, masking failed: RuntimeError]"
    )
    assert record.exc_info is None


def test_chain_keeps_from_none_and_ends_on_a_loop(factory: Any) -> None:
    error, other = ValueError(address("x")), OSError("hidden by from None")
    error.__context__, other.__context__ = other, error
    error.__suppress_context__ = True
    text = _masked_error(factory, error)
    assert text == ("failed\nValueError: https://api.telegram.org/bot***/sendMessage")


def test_cleanup_error_masks_the_object_it_names(
    factory: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    from cio.core import log_redaction

    class Named:
        def __repr__(self) -> str:
            return f"<client {address('cleanup')}>"

    class Broken:
        def __repr__(self) -> str:
            raise RuntimeError(address("cleanup"))

    for named in (Named(), Broken()):
        log_redaction._print_redacted_unraisable(
            SimpleNamespace(
                object=named,
                err_msg=None,
                exc_type=ValueError,
                exc_value=ValueError("reason"),
                exc_traceback=None,
            )
        )
    assert capsys.readouterr().err == (
        "Exception ignored in: <client https://api.telegram.org/bot***/sendMessage>\n"
        "ValueError: reason\n"
        "Exception ignored in: <unprintable object>\n"
        "ValueError: reason\n"
    )


def test_thread_that_exits_prints_nothing(
    factory: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    thread = threading.Thread(target=sys.exit, args=(1,))
    thread.start()
    thread.join()
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("raw", "masked"),
    [
        (
            "https://api.telegram.org:8443/botmade-up/getMe",
            "https://api.telegram.org:8443/bot***/getMe",
        ),
        ("https://x.example/a#token=made-up", "https://x.example/a#token=***"),
        (f"{'a' * 40}https://user:made-up@host/x", f"{'a' * 40}https://***@host/x"),
    ],
)
def test_port_fragment_and_glued_scheme(raw: str, masked: str) -> None:
    from cio.core.log_redaction import redact_url

    assert redact_url(raw) == masked


def test_long_text_without_an_address_is_fast() -> None:
    from cio.core.log_redaction import redact_url

    text = "a." * 25_000 + "@"
    start = time.perf_counter()
    assert redact_url(text) == text
    assert time.perf_counter() - start < 0.5  # 2.3 s before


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
