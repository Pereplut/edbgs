"""Structured JSON logging.

Implements NFR-OPS-03 (structured JSON logs). `/healthz` covers the DB and
Redis portion of that requirement in Phase 0; EDDN connection age and last
EDSM poll age are deferred to Phase 4, when those subsystems exist.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

# Attributes present on every stdlib LogRecord; anything else set via
# `logging.info(..., extra={...})` is treated as caller-supplied context.
_RESERVED_ATTRS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys()) | {
    "message",
    "asctime",
}


class JSONFormatter(logging.Formatter):
    """Render each log record as a single JSON object, one per line."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)

        extra = {key: value for key, value in record.__dict__.items() if key not in _RESERVED_ATTRS}
        if extra:
            payload["extra"] = extra

        return json.dumps(payload, default=str)


def log_extra(**fields: Any) -> dict[str, Any]:
    """Build a safe `extra=` mapping for a log call.

    `Logger.makeRecord` raises `KeyError: Attempt to overwrite 'x' in
    LogRecord` when `extra` contains a name the stdlib already uses —
    `filename`, `module`, `name`, `args` and a dozen others. The failure is
    nasty for two reasons: the names that collide are exactly the ones an
    application wants (`filename` above all), and the record is only built
    when the level is *enabled*, so a call that is fine under a test suite's
    default `WARNING` blows up in production at `INFO`.

    Colliding keys are renamed with a `log_` prefix rather than dropped:
    losing the field silently would trade a crash for missing evidence.
    """
    return {
        (f"log_{key}" if key in _RESERVED_ATTRS else key): value
        for key, value in fields.items()
    }


def configure_logging(level: str = "INFO", *, service: str | None = None) -> None:
    """Configure the root logger to emit structured JSON to stdout.

    Idempotent: replaces any existing handlers, so it is safe to call from
    each process entrypoint (web lifespan, worker startup, eddn startup)
    without accumulating duplicate handlers.
    """
    root = logging.getLogger()
    root.setLevel(level.upper())

    handler = logging.StreamHandler(stream=sys.stdout)
    handler.setFormatter(JSONFormatter())

    root.handlers.clear()
    root.addHandler(handler)

    if service is not None:
        root.info("logging.configured", extra={"service": service})
