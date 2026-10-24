"""One JSON object per log line, plus a middleware that logs one line per request."""

from __future__ import annotations

import json
import logging
import re
import time
import traceback
from pathlib import PurePath
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from app.core.settings import settings

SERVICE_NAME = "inroad-sourcing"


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname,
            "logger": record.name,
            "service": SERVICE_NAME,
            "env": settings.env,
            "message": record.getMessage(),
        }
        # Lets future sourcing jobs attach identifiers (research_run_id,
        # domain, job_id) without touching this formatter.
        extra_fields = getattr(record, "extra_fields", None)
        if extra_fields:
            payload.update(extra_fields)
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        elif record.exc_text:
            payload["exc_info"] = record.exc_text  # already redacted, see below
        return json.dumps(payload)


# --- HTTP client URL redaction (PR #8 gate P10) ----------------------------------
#
# The HTTP client logs every request URL at INFO ("HTTP Request: GET <url>"),
# and the people provider fetches pages whose paths and queries can name a
# person (/team/jane-doe?ref=...). So: the client loggers sit at WARNING,
# and anything they still emit - at any level, in the message, in
# structured fields or in an exception's text - has every URL reduced to its
# scheme and host. Exceptions raised by the HTTP layer are redacted wherever
# they are logged. Application loggers are left exactly as they are.

_HTTP_LOGGERS = ("httpx", "httpcore", "h11", "app.net")
_HTTP_EXCEPTION_MODULES = ("httpx", "httpcore", "h11", "app.net")
_URL = re.compile(r"\b([A-Za-z][A-Za-z0-9+.-]*://)([^\s/?#'\"<>]*)[^\s'\"<>]*")


def redact_urls(text: str) -> str:
    """'https://u:p@acme.test/team/jane-doe?e=x' -> 'https://acme.test/[redacted]'."""

    def origin(match: re.Match[str]) -> str:
        host = match.group(2).rsplit("@", 1)[-1]
        return f"{match.group(1)}{host}/[redacted]"

    return _URL.sub(origin, text)


def _is_http_logger(name: str) -> bool:
    return any(name == prefix or name.startswith(prefix + ".") for prefix in _HTTP_LOGGERS)


def _from_http_layer(exc: BaseException | None) -> bool:
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if type(exc).__module__.startswith(_HTTP_EXCEPTION_MODULES):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


class HttpUrlRedactionFilter(logging.Filter):
    """Installed on the root handler, so it sees records from every logger
    (a logger-level filter would miss propagated records)."""

    def filter(self, record: logging.LogRecord) -> bool:
        if _is_http_logger(record.name):
            record.msg = redact_urls(record.getMessage())
            record.args = None
            extra_fields = getattr(record, "extra_fields", None)
            if isinstance(extra_fields, dict):
                record.extra_fields = {
                    key: redact_urls(value) if isinstance(value, str) else value
                    for key, value in extra_fields.items()
                }
        if record.exc_info and (
            _is_http_logger(record.name) or _from_http_layer(record.exc_info[1])
        ):
            record.exc_text = redact_urls(logging.Formatter().formatException(record.exc_info))
            record.exc_info = None
        return True


def exception_fields(exc: BaseException) -> dict[str, Any]:
    """An exception as fields that are safe to log: its class and where it
    was raised (file:line:function of the innermost frames) - never its
    message, which can echo bound SQL parameters, URLs or scraped text. Use
    instead of logger.exception() wherever such data can be in play."""
    frames = traceback.extract_tb(exc.__traceback__)[-5:]
    return {
        "error_class": type(exc).__name__,
        "error_at": [f"{PurePath(f.filename).name}:{f.lineno}:{f.name}" for f in frames],
    }


def configure_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    handler.addFilter(HttpUrlRedactionFilter())
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(getattr(logging, settings.log_level.upper(), logging.INFO))
    # Per-request INFO lines carry the URL, and google-genai's DEBUG lines
    # can carry response text: off, whatever the root level.
    for name in ("httpx", "httpcore", "google_genai"):
        logging.getLogger(name).setLevel(logging.WARNING)


access_logger = logging.getLogger("app.access")


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        started = time.perf_counter()
        response = await call_next(request)
        duration_ms = (time.perf_counter() - started) * 1000

        fields: dict[str, Any] = {
            "method": request.method,
            "path": request.url.path,
            "status_code": response.status_code,
            "duration_ms": round(duration_ms, 2),
        }
        # Set by app/core/service_auth once a caller authenticates: the
        # audit trail of which service made the request.
        caller = getattr(request.state, "service_caller", None)
        if caller is not None:
            fields["service_caller"] = caller
        token_id = getattr(request.state, "service_token_id", None)
        if token_id is not None:
            fields["service_token_id"] = token_id
        access_logger.info("request", extra={"extra_fields": fields})
        return response
