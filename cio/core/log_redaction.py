"""Credentials never reach a log line or a trace span (petrosa-cio#397, #534, #541, #543).

An address can carry a credential in its userinfo part (``redis://:<password>@host``), in its path (the
chat-service API) or in its query string (``?key=<value>``). :func:`redact_url` replaces that part with ``***``.

:func:`install_log_redaction` applies it to every record, from CIO or from a library, before any handler
(stream, OTLP) sees it: message, arguments of any type, exception, traceback and ``extra`` fields. It chains
onto the log-record factory already installed (e.g. OpenTelemetry's logging instrumentation) and is idempotent.

Spans do not pass through logging: code that writes one uses :func:`redact_url` and :func:`redact_exception`.
"""

from __future__ import annotations

import logging
import re
import sys
import threading
import traceback
from collections.abc import Callable, Mapping
from types import TracebackType
from typing import Any

REDACTED = "***"
# "://", also with slashes escaped in JSON.
_SCHEME_END = re.compile(r":(?:\\{0,8}/){2}")
_HOST = re.compile(r"(?:\[[^\]\s@]{0,60}\]|[\w.\-]{0,253})(?::\d{1,5})?")
# Where an address may end: these characters can also be a raw part of a password.
_ADDRESS_END = re.compile(
    r"""\s|\\{0,8}["'](?=[\s,:;)\]}>"'\\]|$)|</|>(?=[\s,:;)\]}<"'\\]|$)|:(?=\\{0,8}/\\{0,8}/)"""
)
_LOGIN_THEN_QUERY = re.compile(r"@[\w.\-]{1,253}(?::\d{1,5})?/[^@?#]*[?#]")
_ADDRESS_CREDENTIALS = (
    # Chat-service path: /bot<id>:<secret>/method, with or without the host in front.
    (
        "/bot",
        re.compile(
            r"(api\.telegram\.org(?::\d+)?(?:/file)?/bot|/bot(?=\d+(?::|%3A)))[^/\s\"'<>?#\\]+",
            re.IGNORECASE,
        ),
    ),
    # Query parameter whose name ends like a credential's: key, api_key, access_token, X-Amz-Signature...
    (
        "=",
        re.compile(
            r"([?&#](?:[\w.\-]{0,64}(?:key|token|secret|password|passwd|signature|credential)|sig|auth|authorization|pass|pwd)=)"
            r"[^&\s\"'<>#\\]+",
            re.IGNORECASE,
        ),
    ),
    # user:password with nothing behind it: the rest of the address was cut off.
    (
        "/",
        re.compile(
            r"""(:(?:\\{0,8}/){2})[\w.+%~\-]*:(?!\d{1,5}(?!\w))[^\s/\\"']\S*?(?=\\{0,8}["'](?:[\s,:;)\]}>"'\\]|$)|</|\s|$)"""
        ),
    ),
    # Address parsers repeat the start of a password with a raw slash as if it were the port.
    (
        "ort",
        re.compile(
            r"((?:cast to integer value as|Invalid port:) )(?:'(?:\\.|[^'\\\s])*'|\S+)"
        ),
    ),
)


def _host_end(text: str, start: int) -> int:
    host = _HOST.match(text, start)
    return host.end() if host else start


def _mask_login(address: str, web: bool) -> str:
    """``address`` (the part after ``://``) with its login replaced by ``***``."""
    at = address.rfind("@")
    if at < 0:
        return address
    bare = address[: _host_end(address, 0)]
    if address.startswith(("/", "\\/"), len(bare)) and not bare.startswith(":"):
        # host/path@... : the "@" is not a login's. "user:12/x@host" looks the same as
        # "host:80/path@..."; only web and file addresses have such paths.
        if web or not bare or "?" in address[: address.find("@")]:
            return address
    if web and (login := _LOGIN_THEN_QUERY.search(address)):
        at = login.start()
    return REDACTED + address[at:]


def _mask_logins(text: str) -> str:
    """Mask the login part of every address, also with raw quotes, brackets or slashes in the password.

    Such a character ends the address only when a whole address (``host[:port][/path]``) stands before
    it; otherwise it belongs to the password. Linear in the length of ``text``.
    """
    last_at = text.rfind("@")
    parts = []
    done = 0
    while (scheme := _SCHEME_END.search(text, done, last_at + 1)) is not None:
        start = seen = scheme.end()
        # ":12" without a host is the start of a password, not a port.
        host_end = start if text.startswith(":", start) else _host_end(text, start)
        end = len(text)
        login_seen = False
        for mark in _ADDRESS_END.finditer(text, start):
            stop = mark.start()
            if at := text.rfind("@", seen, stop) + 1:
                host_end = _host_end(text, at)
                login_seen = True
            seen = stop
            whole = host_end == stop or text[host_end] in "/?#,\\"
            # A next address after an "@": whatever glues the two, each has its own login.
            whole = whole or (login_seen and mark.group() == ":")
            if whole or stop > last_at or mark.group().isspace():
                end = stop
                break
        web = text[max(0, scheme.start() - 5) : scheme.start()].lower()
        parts.append(text[done:start])
        parts.append(
            _mask_login(text[start:end], web.endswith(("http", "https", "ws", "wss")))
        )
        done = end
    parts.append(text[done:])
    return "".join(parts)


def redact_url(text: Any) -> Any:
    """``text`` with the credentials of every address in it replaced by ``***``; non-strings pass through."""
    if not isinstance(text, str):
        return text
    text = _mask_logins(text)
    for marker, pattern in _ADDRESS_CREDENTIALS:
        if marker in text:
            text = pattern.sub(rf"\g<1>{REDACTED}", text)
    return text


def _redact_value(value: Any) -> Any:
    """``value`` itself, or its masked text when its text holds a credential (URL objects, exceptions, dicts)."""
    if value is None or isinstance(value, bool | int | float):
        return value
    text = str(value)
    clean = redact_url(text)
    return value if clean == text else clean


def _redact_exception(exc: BaseException, seen: set[int]) -> BaseException:
    """A stand-in with the same type name, traceback and chain as ``exc``, and masked text."""
    seen.add(id(exc))
    kind = type(exc)
    names = {"__module__": kind.__module__, "__qualname__": kind.__qualname__}
    stand_in: BaseException
    if isinstance(exc, BaseExceptionGroup):
        inner = [_redact_exception(child, seen) for child in exc.exceptions]
        group = type(kind.__name__, (BaseExceptionGroup,), names)
        stand_in = group(redact_url(exc.message), inner)
    else:
        stand_in = type(kind.__name__, (Exception,), names)(redact_url(str(exc)))
    stand_in.__traceback__ = exc.__traceback__
    for link in ("__cause__", "__context__"):
        linked = getattr(exc, link)
        if linked is not None and id(linked) not in seen:
            setattr(stand_in, link, _redact_exception(linked, seen))
    stand_in.__suppress_context__ = exc.__suppress_context__
    for note in getattr(exc, "__notes__", ()):
        stand_in.add_note(redact_url(str(note)))
    return stand_in


def redact_exception(exc: BaseException) -> BaseException:
    """``exc`` itself, or a masked stand-in when its printed form holds a credential. Never raises."""
    try:
        trace = "".join(traceback.format_exception(exc))
        return exc if redact_url(trace) == trace else _redact_exception(exc, set())
    except Exception as error:
        return RuntimeError(
            f"{type(exc).__name__} withheld, masking failed: {type(error).__name__}"
        )


def _redact_record(record: logging.LogRecord) -> logging.LogRecord:
    try:
        try:
            message = record.getMessage()
        except Exception:  # bad format string: logging would print the raw arguments
            message = f"{record.msg} {record.args!r}"
        clean = redact_url(message)
        if clean != message:
            record.msg, record.args = clean, ()
        record.stack_info = redact_url(record.stack_info)
        if record.exc_info and record.exc_info[1] is not None:
            kind, exc, tb = record.exc_info
            trace = "".join(traceback.format_exception(kind, exc, tb))
            if redact_url(trace) != trace:
                try:
                    masked = _redact_exception(exc, set())
                    record.exc_info = (type(masked), masked, tb)
                except Exception as error:
                    record.msg = f"{clean} [exception withheld, masking failed: {type(error).__name__}]"
                    record.args, record.exc_info = (), None
    except (
        Exception
    ) as error:  # logging must never break the caller, nor fall back to the raw text
        record.msg = f"log record withheld, masking failed: {type(error).__name__}"
        record.args, record.exc_info, record.stack_info = (), None, None
    return record


_make_record = logging.Logger.makeRecord


def _make_redacted_record(
    self: logging.Logger,
    name: str,
    level: int,
    fn: str,
    lno: int,
    msg: object,
    args: Any,
    exc_info: Any,
    func: str | None = None,
    extra: Mapping[str, object] | None = None,
    sinfo: str | None = None,
) -> logging.LogRecord:
    """``extra`` is added after the factory ran, and the OTLP handler exports it: mask it here."""
    if extra:
        fields: dict[str, object] = {}
        for key, value in extra.items():
            try:
                fields[key] = _redact_value(value)
            except Exception:
                fields[key] = REDACTED
        extra = fields
    return _make_record(
        self, name, level, fn, lno, msg, args, exc_info, func, extra, sinfo
    )


def _print_redacted_crash(
    kind: type[BaseException], exc: BaseException | None, tb: TracebackType | None
) -> None:
    sys.stderr.write(redact_url("".join(traceback.format_exception(kind, exc, tb))))


def _print_redacted_thread_crash(args: threading.ExceptHookArgs) -> None:
    if args.exc_type is not SystemExit:
        _print_redacted_crash(args.exc_type, args.exc_value, args.exc_traceback)


def _print_redacted_unraisable(args: Any) -> None:
    """An error Python cannot raise, e.g. in ``__del__``: it prints these itself."""
    try:
        source = redact_url(repr(args.object))
    except Exception:
        source = "<unprintable object>"
    sys.stderr.write(f"{args.err_msg or 'Exception ignored in'}: {source}\n")
    _print_redacted_crash(args.exc_type, args.exc_value, args.exc_traceback)


def install_log_redaction() -> None:
    """Mask every new log record and the output of unhandled exceptions (once per process)."""
    logging.Logger.makeRecord = _make_redacted_record  # type: ignore[method-assign]
    sys.excepthook = _print_redacted_crash
    threading.excepthook = _print_redacted_thread_crash
    sys.unraisablehook = _print_redacted_unraisable

    current: Callable[..., logging.LogRecord] = logging.getLogRecordFactory()
    if getattr(current, "_cio_redacts_credentials", False):
        return

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        return _redact_record(current(*args, **kwargs))

    factory._cio_redacts_credentials = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)
