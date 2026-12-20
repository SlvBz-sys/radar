"""Structured JSON logging to stdout with a context-local job_id."""

from __future__ import annotations

import json
import logging
import sys
from contextvars import ContextVar, Token
from datetime import UTC, datetime
from typing import TextIO

from radar.core.timeutil import format_utc

_job_id_var: ContextVar[int | None] = ContextVar("radar_job_id", default=None)


def current_job_id() -> int | None:
    """Return the job id bound in the current context, if any."""
    return _job_id_var.get()


def bind_job_id(job_id: int) -> Token[int | None]:
    """Bind a job id to the current context; pass the token to reset_job_id()."""
    return _job_id_var.set(job_id)


def reset_job_id(token: Token[int | None]) -> None:
    """Restore the previous job id binding."""
    _job_id_var.reset(token)


class JsonFormatter(logging.Formatter):
    """Render a LogRecord as a single-line JSON object."""

    def format(self, record: logging.LogRecord) -> str:
        event = getattr(record, "event", None)
        if not isinstance(event, str) or not event:
            event = record.getMessage()

        component = getattr(record, "component", None)
        if not isinstance(component, str) or not component:
            component = record.name.removeprefix("radar.")

        record_job_id = getattr(record, "job_id", None)
        job_id = record_job_id if isinstance(record_job_id, int) else _job_id_var.get()

        payload: dict[str, object] = {
            "ts": format_utc(datetime.fromtimestamp(record.created, UTC)),
            "level": record.levelname,
            "event": event,
            "component": component,
            "job_id": job_id,
            "message": record.getMessage(),
        }

        duration_ms = getattr(record, "duration_ms", None)
        if isinstance(duration_ms, (int, float)):
            payload["duration_ms"] = duration_ms

        if record.exc_info:
            payload["error"] = self.formatException(record.exc_info)

        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def configure_logging(level: str, *, stream: TextIO | None = None) -> None:
    """Configure the root logger to emit JSON lines to stdout."""
    handler = logging.StreamHandler(stream if stream is not None else sys.stdout)
    handler.setFormatter(JsonFormatter())

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level.upper())


def get_logger(component: str) -> logging.Logger:
    """Return a logger whose records are attributed to ``component``."""
    return logging.getLogger(f"radar.{component}")
