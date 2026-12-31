from __future__ import annotations

import atexit
import contextlib
import copy
import errno
import json
import logging
import logging.config
import logging.handlers
import os
import re
import socket
import ssl
import sys
import threading
import time
import traceback
from collections.abc import Callable
from datetime import UTC, datetime
from types import TracebackType
from typing import cast

from fastapi import Request
from uvicorn.config import LOGGING_CONFIG
from uvicorn.logging import AccessFormatter, DefaultFormatter

from app.core.types import JsonValue
from app.core.utils.request_id import get_request_id

_SECRET_KEY_NAME = r"(?:password|passwd|pwd|token|secret|api[_-]?key|authorization)"
_QUOTED_SECRET_PATTERN = re.compile(
    rf"(?i)(([\"'])[^\"']*{_SECRET_KEY_NAME}[^\"']*\2\s*[:=]\s*)([\"'])(?:\\.|(?!\3)[^\\])*\3?"
)
_TOKEN_SHAPE_PATTERN = re.compile(
    r"sk-ant-[A-Za-z0-9_-]+|sk-[A-Za-z0-9_-]{20,}|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]*"
)
_SENSITIVE_LOG_VALUE_PATTERNS = (
    re.compile(r"(?i)(password|passwd|pwd|token|secret|api[_-]?key)(\s*[=:]\s*)([^\s,&]+)"),
    re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]+"),
    re.compile(r"(?i)(authorization\s*[=:]\s*)(?!\s*bearer\b)([^,&]+)"),
)
_LOG_REDACTION = "[REDACTED]"
_MAX_LOG_VALUE_CHARS = 1000


def redact_log_value(value: str | None) -> str | None:
    collapsed = _collapse_log_value(value)
    if collapsed is None:
        return None
    redacted = _QUOTED_SECRET_PATTERN.sub(_redact_quoted_secret, collapsed)
    redacted = _TOKEN_SHAPE_PATTERN.sub(_LOG_REDACTION, redacted)
    redacted = _SENSITIVE_LOG_VALUE_PATTERNS[0].sub(_redact_keyed_secret, redacted)
    redacted = _SENSITIVE_LOG_VALUE_PATTERNS[1].sub(_redact_bearer_token, redacted)
    redacted = _SENSITIVE_LOG_VALUE_PATTERNS[2].sub(_redact_authorization_value, redacted)
    return _truncate_log_value(redacted)


def _redact_quoted_secret(match: re.Match[str]) -> str:
    return f"{match.group(1)}{match.group(3)}{_LOG_REDACTION}{match.group(3)}"


def _redact_keyed_secret(match: re.Match[str]) -> str:
    return f"{match.group(1)}{match.group(2)}{_LOG_REDACTION}"


def _redact_bearer_token(match: re.Match[str]) -> str:
    return f"{match.group(1)}{_LOG_REDACTION}"


def _redact_authorization_value(match: re.Match[str]) -> str:
    return f"{match.group(1)}{_LOG_REDACTION}"


def _utc_converter(seconds: float | None) -> time.struct_time:
    return time.gmtime(seconds)


type ExcInfo = tuple[type[BaseException] | None, BaseException | None, TracebackType | None]


_DNS_CODES = {value: name for name, value in vars(socket).items() if name.startswith("EAI_")}
_FIXED_CODE = re.compile(r"[A-Z0-9_]{1,60}")
_MAX_CHAIN = 12
_MAX_FRAMES = 40


def _fixed_code(value: object) -> str:
    return f": {value}" if isinstance(value, str) and _FIXED_CODE.fullmatch(value) else ""


def _exception_line(exc: BaseException) -> str:
    name = f"{type(exc).__module__}.{type(exc).__qualname__}".removeprefix("builtins.")
    if isinstance(exc, ssl.SSLError):
        return name + _fixed_code(exc.reason)
    if isinstance(exc, socket.gaierror):
        return name + _fixed_code(_DNS_CODES.get(exc.errno))
    if isinstance(exc, OSError) and type(exc.errno) is int and exc.errno in errno.errorcode:
        return f"{name}: [Errno {exc.errno}] {os.strerror(exc.errno)}"
    original = getattr(exc, "orig", None)
    if isinstance(original, BaseException):
        codes = (getattr(original, key, None) for key in ("sqlstate", "pgcode", "sqlite_errorname"))
        return f"{name}: {type(original).__qualname__}" + next(filter(None, map(_fixed_code, codes)), "")
    return name


def _exception_chain(exc: BaseException, seen: set[int]) -> list[str]:
    seen.add(id(exc))
    lines: list[str] = []
    earlier = exc.__cause__ if exc.__cause__ is not None or exc.__suppress_context__ else exc.__context__
    if earlier is not None and id(earlier) not in seen:
        lines = [*_exception_chain(earlier, seen), "", "Then:", ""] if len(seen) < _MAX_CHAIN else ["(more before)", ""]
    frames = traceback.format_tb(exc.__traceback__, limit=-_MAX_FRAMES)
    lines += ["Traceback (most recent call last):", *(line.rstrip() for line in frames), _exception_line(exc)]
    if isinstance(exc, BaseExceptionGroup):
        for inner in exc.exceptions:
            if id(inner) not in seen and len(seen) < _MAX_CHAIN:
                lines += ["", "Inside the group:", "", *_exception_chain(inner, seen)]
    return lines


def exception_without_words(exc_info: ExcInfo) -> str:
    try:
        exc = exc_info[1]
        return "\n".join(_exception_chain(exc, set())) if exc is not None else "No exception"
    except Exception:
        return getattr(exc_info[0], "__qualname__", "Exception")


def _log_thread_crash(args: threading.ExceptHookArgs) -> None:
    if args.exc_type is not SystemExit:
        crash = (args.exc_type, args.exc_value, args.exc_traceback)
        logging.getLogger("app.crash").error("A background thread crashed", exc_info=cast(ExcInfo, crash))


def _write_unraisable(args: sys.UnraisableHookArgs) -> None:
    crash = cast(ExcInfo, (args.exc_type, args.exc_value, args.exc_traceback))
    with contextlib.suppress(Exception):
        os.write(2, f"An error could not be raised\n{exception_without_words(crash)}\n".encode())


def install_crash_hooks() -> None:
    logging.raiseExceptions = False
    threading.excepthook = _log_thread_crash
    sys.unraisablehook = _write_unraisable


class WordlessExceptionFormatter(logging.Formatter):
    def formatException(self, ei: ExcInfo) -> str:
        return exception_without_words(ei)


class UtcDefaultFormatter(DefaultFormatter):
    converter: Callable[[float | None], time.struct_time] = staticmethod(_utc_converter)

    def formatException(self, ei: ExcInfo) -> str:
        return exception_without_words(ei)


class UtcAccessFormatter(AccessFormatter):
    converter: Callable[[float | None], time.struct_time] = staticmethod(_utc_converter)


class WordlessQueueHandler(logging.handlers.QueueHandler):
    def handleError(self, record: logging.LogRecord) -> None:
        with contextlib.suppress(Exception):
            sys.stderr.write(f"A log line could not be written: {record.name}:{record.lineno}\n")

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        if record.exc_info:
            record = copy.copy(record)
            record.exc_text = None
        return super().prepare(record)


class ArgsPreservingQueueHandler(WordlessQueueHandler):
    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        record = copy.copy(record)
        record.exc_text = exception_without_words(record.exc_info) if record.exc_info else None
        record.exc_info = None
        record.stack_info = None
        return record


class JsonFormatter(WordlessExceptionFormatter):
    def __init__(self) -> None:
        super().__init__()

    def format(self, record: logging.LogRecord) -> str:
        log_entry = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }

        try:
            from app.core.tracing.otel import get_current_span_id, get_current_trace_id

            trace_id = get_current_trace_id()
            span_id = get_current_span_id()
            if trace_id:
                log_entry["trace_id"] = trace_id
            if span_id:
                log_entry["span_id"] = span_id
        except Exception:
            pass

        excluded_keys = {
            "name",
            "msg",
            "args",
            "levelname",
            "levelno",
            "pathname",
            "filename",
            "module",
            "exc_info",
            "exc_text",
            "stack_info",
            "lineno",
            "funcName",
            "created",
            "msecs",
            "relativeCreated",
            "thread",
            "threadName",
            "processName",
            "process",
            "message",
            "taskName",
        }

        for key, value in record.__dict__.items():
            if key not in excluded_keys:
                try:
                    json.dumps(value)
                    log_entry[key] = value
                except (TypeError, ValueError):
                    log_entry[key] = str(value)

        if record.exc_info:
            log_entry["exception"] = self.formatException(record.exc_info)

        return json.dumps(log_entry, default=str)


class JsonAccessFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        log_entry: dict[str, JsonValue] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "level": record.levelname,
            "logger": record.name,
            "type": "access",
            "client": getattr(record, "client_addr", None),
            "request": getattr(record, "request_line", None),
            "status": getattr(record, "status_code", None),
        }
        return json.dumps(log_entry, default=str)


type LogConfigValue = str | bool | None | dict[str, "LogConfigValue"]
type LogConfig = dict[str, LogConfigValue]


def build_log_config() -> LogConfig:
    from app.core.config.settings import get_settings

    config = copy.deepcopy(LOGGING_CONFIG)
    formatters = config.setdefault("formatters", {})
    config["filters"] = {"known_words": {"()": "app.core.known_words.KnownWordsFilter"}}
    formatters["queued"] = {"()": "app.core.runtime_logging.WordlessExceptionFormatter"}
    handlers = config.setdefault("handlers", {})
    settings = get_settings()

    if settings.log_format == "json":
        formatters["default"] = {
            "()": "app.core.runtime_logging.JsonFormatter",
        }
    else:
        formatters["default"] = {
            "()": "app.core.runtime_logging.UtcDefaultFormatter",
            "fmt": "%(asctime)s %(levelprefix)s %(name)s %(message)s",
            "datefmt": "%Y-%m-%dT%H:%M:%SZ",
            "use_colors": None,
        }

    if settings.log_format == "json":
        formatters["access"] = {
            "()": "app.core.runtime_logging.JsonAccessFormatter",
        }
    else:
        formatters["access"] = {
            "()": "app.core.runtime_logging.UtcAccessFormatter",
            "fmt": '%(asctime)s %(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s',
            "datefmt": "%Y-%m-%dT%H:%M:%SZ",
            "use_colors": None,
        }

    handlers.setdefault(
        "default", {"class": "logging.StreamHandler", "formatter": "default", "stream": "ext://sys.stderr"}
    )
    config["root"] = {
        "handlers": ["default"],
        "level": "INFO",
    }
    _queue_stream_handlers(handlers)
    return cast(LogConfig, config)


_QUEUED_HANDLER_NAMES = ("default", "access")
_STREAM_SUFFIX = "_stream"


def _queue_stream_handlers(handlers: dict[str, object]) -> None:

    for name in _QUEUED_HANDLER_NAMES:
        stream = handlers.get(name)
        if not isinstance(stream, dict) or str(stream.get("class", "")).endswith("QueueHandler"):
            continue
        stream_name = f"{name}{_STREAM_SUFFIX}"
        handlers[stream_name] = stream
        handler_class = (
            "app.core.runtime_logging.ArgsPreservingQueueHandler"
            if name == "access"
            else "app.core.runtime_logging.WordlessQueueHandler"
        )
        handlers[name] = {
            "class": handler_class,
            "queue": "queue.SimpleQueue",
            "formatter": "queued",
            "filters": ["known_words"],
            "handlers": [stream_name],
            "respect_handler_level": True,
        }


def start_log_listeners() -> list[logging.handlers.QueueListener]:

    started: list[logging.handlers.QueueListener] = []
    for name in _QUEUED_HANDLER_NAMES:
        handler = logging.getHandlerByName(name)
        listener = getattr(handler, "listener", None)
        if listener is None:
            continue
        if getattr(listener, "_thread", None) is None:
            listener.start()
            atexit.register(_stop_listener, listener)
        started.append(listener)
    return started


def _stop_listener(listener: logging.handlers.QueueListener) -> None:
    try:
        if getattr(listener, "_thread", None) is not None:
            listener.stop()
    except Exception:  # noqa: BLE001
        pass


def configure_runtime_logging() -> LogConfig:

    config = build_log_config()
    logging.config.dictConfig(cast(dict[str, object], config))
    start_log_listeners()
    install_crash_hooks()
    return config


def model_door_log_config() -> dict[str, object]:
    config = copy.deepcopy(LOGGING_CONFIG)
    config["formatters"]["default"]["()"] = "app.core.runtime_logging.UtcDefaultFormatter"
    return config


def log_error_response(
    logger: logging.Logger,
    request: Request,
    status_code: int,
    code: str | None,
    message: str | None,
    *,
    category: str,
    exc_info: bool = False,
) -> None:
    level = logging.ERROR if status_code >= 500 else logging.WARNING
    request_id = get_request_id()
    safe_message = redact_log_value(message)
    logger.log(
        level,
        "%s request_id=%s method=%s path=%s status=%s code=%s message=%s",
        category,
        request_id,
        request.method,
        request.url.path,
        status_code,
        code,
        safe_message,
        extra={
            "request_id": request_id,
            "method": request.method,
            "path": request.url.path,
            "status_code": status_code,
            "error_code": code,
            "error_message": safe_message,
            "error_category": category,
        },
        exc_info=exc_info,
    )


def _collapse_log_value(value: str | None) -> str | None:
    if value is None:
        return None
    collapsed = " ".join(value.split())
    return collapsed or None


def _truncate_log_value(value: str) -> str:
    if len(value) <= _MAX_LOG_VALUE_CHARS:
        return value
    return f"{value[:_MAX_LOG_VALUE_CHARS]}... [truncated]"
