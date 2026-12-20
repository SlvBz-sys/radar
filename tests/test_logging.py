from __future__ import annotations

import io
import json

from radar.core.logging import (
    bind_job_id,
    configure_logging,
    current_job_id,
    get_logger,
    reset_job_id,
)
from radar.core.timeutil import parse_utc


def test_json_logging_with_job_id_context() -> None:
    stream = io.StringIO()
    configure_logging("INFO", stream=stream)
    logger = get_logger("core.test")

    assert current_job_id() is None
    token = bind_job_id(42)
    try:
        assert current_job_id() == 42
        logger.info("database upgraded", extra={"event": "db_upgraded"})
    finally:
        reset_job_id(token)
    assert current_job_id() is None

    logger.warning("second line", extra={"event": "second_event", "duration_ms": 12.5})

    lines = stream.getvalue().strip().splitlines()
    assert len(lines) == 2

    first = json.loads(lines[0])
    assert first["level"] == "INFO"
    assert first["event"] == "db_upgraded"
    assert first["component"] == "core.test"
    assert first["job_id"] == 42
    assert first["message"] == "database upgraded"
    assert "duration_ms" not in first
    assert parse_utc(first["ts"]).tzinfo is not None

    second = json.loads(lines[1])
    assert second["level"] == "WARNING"
    assert second["event"] == "second_event"
    assert second["component"] == "core.test"
    assert second["job_id"] is None
    assert second["message"] == "second line"
    assert second["duration_ms"] == 12.5
    assert set(first) == {"ts", "level", "event", "component", "job_id", "message"}


def test_nested_job_id_bindings_restore_previous_value() -> None:
    token_outer = bind_job_id(1)
    token_inner = bind_job_id(2)
    try:
        assert current_job_id() == 2
        reset_job_id(token_inner)
        assert current_job_id() == 1
    finally:
        reset_job_id(token_outer)
    assert current_job_id() is None
