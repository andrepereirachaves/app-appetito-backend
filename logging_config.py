"""Structured (JSON) logging for the Appetito core backend.

Configured by environment variable only:
- ``LOG_LEVEL``: DEBUG, INFO (default), WARNING, ERROR or CRITICAL.

Each log line is a single JSON object written to stdout with timestamp,
level, logger name, message and optional exception stack. Callers must
never pass secrets, tokens, payloads or credentials as log arguments.
"""

import json
import logging
import os
import sys
from datetime import datetime, timezone

_VALID_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


def resolve_log_level(raw: str | None = None) -> int:
    name = (raw if raw is not None else os.environ.get("LOG_LEVEL", "INFO")).strip().upper()
    if name not in _VALID_LEVELS:
        name = "INFO"
    return getattr(logging, name)


class JsonFormatter(logging.Formatter):
    """Formats a record as one JSON line (no secrets; message only)."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging() -> None:
    """Configure root and uvicorn loggers to emit structured JSON logs."""
    level = resolve_log_level()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())

    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)

    # Uvicorn installs its own handlers when started from the CLI. Redirect
    # its loggers to the root JSON handler so every line shares one format.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers[:] = []
        uvicorn_logger.propagate = True
        uvicorn_logger.setLevel(level)
