"""Structured logging configuration.

Supports multiple output formats:
- JSON: Structured logs for log aggregation systems
- Console: Colorized output for development
- Plain: Simple text format
"""

from __future__ import annotations

import logging
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from config.settings import LoggingSettings


class JSONFormatter(logging.Formatter):
    """JSON log formatter for structured logging."""

    def format(self, record: logging.LogRecord) -> str:
        import json

        log_data = {
            "timestamp": datetime.utcnow().isoformat() + "Z",
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }

        # Add location info
        if record.pathname:
            log_data["location"] = {
                "file": record.filename,
                "line": record.lineno,
                "function": record.funcName,
            }

        # Add exception info
        if record.exc_info:
            log_data["exception"] = self.formatException(record.exc_info)

        # Add extra fields
        for key, value in record.__dict__.items():
            if key not in (
                "name", "msg", "args", "created", "filename", "funcName",
                "levelname", "levelno", "lineno", "module", "msecs",
                "pathname", "process", "processName", "relativeCreated",
                "stack_info", "exc_info", "exc_text", "thread", "threadName",
                "message", "taskName",
            ):
                log_data[key] = value

        return json.dumps(log_data, default=str)


class ConsoleFormatter(logging.Formatter):
    """Colorized console formatter for development."""

    COLORS = {
        "DEBUG": "\033[36m",     # Cyan
        "INFO": "\033[32m",      # Green
        "WARNING": "\033[33m",   # Yellow
        "ERROR": "\033[31m",     # Red
        "CRITICAL": "\033[35m",  # Magenta
    }
    RESET = "\033[0m"

    def format(self, record: logging.LogRecord) -> str:
        color = self.COLORS.get(record.levelname, "")
        timestamp = datetime.now().strftime("%H:%M:%S")

        formatted = f"{color}{timestamp} [{record.levelname:8}]{self.RESET} "
        formatted += f"{record.name}: {record.getMessage()}"

        if record.exc_info:
            formatted += "\n" + self.formatException(record.exc_info)

        return formatted


class PlainFormatter(logging.Formatter):
    """Simple plain text formatter."""

    def __init__(self):
        super().__init__(
            fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )


def configure_logging(
    settings: LoggingSettings | None = None,
    level: str | None = None,
    format_type: str | None = None,
    log_file: Path | None = None,
) -> None:
    """Configure application logging.

    Args:
        settings: Logging settings object.
        level: Log level override (DEBUG, INFO, WARNING, ERROR, CRITICAL).
        format_type: Format override (json, console, plain).
        log_file: Log file path override.
    """
    if settings is None:
        from config.settings import get_settings
        settings = get_settings().logging

    # Determine settings
    log_level = getattr(logging, level or settings.level)
    fmt = format_type or settings.format
    file_path = log_file or settings.file

    # Create formatter
    if fmt == "json":
        formatter = JSONFormatter()
    elif fmt == "console":
        formatter = ConsoleFormatter()
    else:
        formatter = PlainFormatter()

    # Configure root logger
    root_logger = logging.getLogger()
    root_logger.setLevel(log_level)

    # Remove existing handlers
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)

    # Add console handler
    console_handler = logging.StreamHandler(sys.stderr)
    console_handler.setLevel(log_level)
    console_handler.setFormatter(formatter)
    root_logger.addHandler(console_handler)

    # Add file handler if configured
    if file_path:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        from logging.handlers import RotatingFileHandler
        file_handler = RotatingFileHandler(
            file_path,
            maxBytes=settings.max_bytes,
            backupCount=settings.backup_count,
        )
        file_handler.setLevel(log_level)
        # Always use JSON for file logging
        file_handler.setFormatter(JSONFormatter())
        root_logger.addHandler(file_handler)

    # Set levels for noisy libraries
    logging.getLogger("paramiko").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


def get_logger(name: str) -> logging.Logger:
    """Get a logger with the given name.

    Args:
        name: Logger name (usually __name__).

    Returns:
        Configured logger.
    """
    return logging.getLogger(name)


class LogContext:
    """Context manager for adding structured context to logs."""

    def __init__(self, logger: logging.Logger, **context):
        """Initialize log context.

        Args:
            logger: Logger to add context to.
            **context: Key-value pairs to add to all logs.
        """
        self._logger = logger
        self._context = context
        self._adapter: Optional[logging.LoggerAdapter] = None

    def __enter__(self) -> logging.LoggerAdapter:
        self._adapter = logging.LoggerAdapter(self._logger, self._context)
        return self._adapter

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self._adapter = None
