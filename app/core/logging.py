"""One JSON object per log line, plus a middleware that logs one line per request."""

from __future__ import annotations

import json
import logging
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
        return json.dumps(payload)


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
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(getattr(logging, settings.log_level.upper(), logging.INFO))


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
        access_logger.info("request", extra={"extra_fields": fields})
        return response
