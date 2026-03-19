"""Structured logging setup with coloured console, file rotation, and JSON output.

Usage::

    from bots.shared.logger import setup_logging

    # Development (coloured console):
    setup_logging(level="DEBUG")

    # Production (JSON to file):
    setup_logging(level="INFO", log_file="/var/log/pqbot.log", json_format=True)

    # Mixed (coloured console + rotated file):
    setup_logging(level="DEBUG", log_file="data/bot.log")
"""
from __future__ import annotations

import json
import logging
import logging.handlers
import re
import sys
from datetime import datetime, timezone
from typing import Optional

# Patterns that look like secrets (hex keys, API keys, etc.).
_SECRET_PATTERNS = [
    re.compile(r"(0x[0-9a-fA-F]{10})[0-9a-fA-F]+"),        # Ethereum private keys
    re.compile(r"(pk_[a-zA-Z0-9]{6})[a-zA-Z0-9]+"),         # API keys with pk_ prefix
    re.compile(r"(sk_[a-zA-Z0-9]{6})[a-zA-Z0-9]+"),         # API secrets with sk_ prefix
    re.compile(r"(key[_-]?[a-zA-Z0-9]{4})[a-zA-Z0-9]{8,}"), # Generic key patterns
]

# ANSI colour codes for console output.
_COLOURS = {
    "DEBUG": "\033[36m",     # cyan
    "INFO": "\033[32m",      # green
    "WARNING": "\033[33m",   # yellow
    "ERROR": "\033[31m",     # red
    "CRITICAL": "\033[41m",  # red background
}
_RESET = "\033[0m"
_DIM = "\033[2m"


def _redact(message: str) -> str:
    """Redact potential secrets from a log message.

    Replaces the tail of patterns that look like private keys or API secrets
    with asterisks while preserving enough prefix for identification.

    Args:
        message: The raw log message.

    Returns:
        The message with secrets redacted.
    """
    for pattern in _SECRET_PATTERNS:
        message = pattern.sub(r"\1****", message)
    return message


# ---------------------------------------------------------------------------
# Formatters
# ---------------------------------------------------------------------------

class _ColouredFormatter(logging.Formatter):
    """Coloured console formatter with optional secret redaction.

    Format: ``HH:MM:SS | LEVEL    | logger | message``
    """

    def __init__(self, redact_secrets: bool = True):
        super().__init__()
        self._redact = redact_secrets

    def format(self, record: logging.LogRecord) -> str:
        """Format a log record with ANSI colours."""
        colour = _COLOURS.get(record.levelname, "")
        ts = datetime.fromtimestamp(record.created, tz=timezone.utc).strftime("%H:%M:%S")
        name = record.name.split(".")[-1] if "." in record.name else record.name
        msg = record.getMessage()
        if self._redact:
            msg = _redact(msg)

        # Include exception info if present.
        if record.exc_info and record.exc_info[0] is not None:
            exc_text = self.formatException(record.exc_info)
            if self._redact:
                exc_text = _redact(exc_text)
            msg = f"{msg}\n{exc_text}"

        return (
            f"{_DIM}{ts}{_RESET} | "
            f"{colour}{record.levelname:<8}{_RESET} | "
            f"{_DIM}{name:<12}{_RESET} | "
            f"{msg}"
        )


class _JsonFormatter(logging.Formatter):
    """JSON-lines formatter for structured logging in production.

    Each line is a self-contained JSON object.
    """

    def __init__(self, redact_secrets: bool = True):
        super().__init__()
        self._redact = redact_secrets

    def format(self, record: logging.LogRecord) -> str:
        """Format a log record as a JSON line."""
        msg = record.getMessage()
        if self._redact:
            msg = _redact(msg)

        entry = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": msg,
        }

        if record.exc_info and record.exc_info[0] is not None:
            exc_text = self.formatException(record.exc_info)
            if self._redact:
                exc_text = _redact(exc_text)
            entry["exception"] = exc_text

        return json.dumps(entry, default=str)


class _PlainFileFormatter(logging.Formatter):
    """Plain-text formatter for file logging with secret redaction."""

    def __init__(self, redact_secrets: bool = True):
        super().__init__(
            fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        self._redact = redact_secrets

    def format(self, record: logging.LogRecord) -> str:
        """Format with optional redaction."""
        result = super().format(record)
        if self._redact:
            result = _redact(result)
        return result


# ---------------------------------------------------------------------------
# Setup function
# ---------------------------------------------------------------------------

def setup_logging(
    level: str = "INFO",
    log_file: Optional[str] = None,
    json_format: bool = False,
    max_bytes: int = 10 * 1024 * 1024,  # 10 MB
    backup_count: int = 5,
    redact_secrets: bool = True,
) -> None:
    """Configure the root logger with console and optional file handlers.

    Args:
        level: Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL).
        log_file: Optional path for file logging with rotation.
        json_format: If True, use JSON-lines format for both console and file.
        max_bytes: Maximum log file size before rotation (default 10 MB).
        backup_count: Number of rotated log files to keep (default 5).
        redact_secrets: If True, redact patterns that look like secrets.
    """
    root = logging.getLogger()

    # Resolve level.
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    root.setLevel(numeric_level)

    # Remove existing handlers to allow reconfiguration.
    root.handlers.clear()

    # Console handler.
    console = logging.StreamHandler(sys.stderr)
    console.setLevel(numeric_level)
    if json_format:
        console.setFormatter(_JsonFormatter(redact_secrets=redact_secrets))
    else:
        console.setFormatter(_ColouredFormatter(redact_secrets=redact_secrets))
    root.addHandler(console)

    # File handler (optional).
    if log_file:
        file_handler = logging.handlers.RotatingFileHandler(
            log_file,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        file_handler.setLevel(numeric_level)
        if json_format:
            file_handler.setFormatter(_JsonFormatter(redact_secrets=redact_secrets))
        else:
            file_handler.setFormatter(_PlainFileFormatter(redact_secrets=redact_secrets))
        root.addHandler(file_handler)

    # Quiet noisy third-party loggers.
    for noisy in ("httpx", "httpcore", "urllib3", "web3", "asyncio"):
        logging.getLogger(noisy).setLevel(max(numeric_level, logging.WARNING))

    logger = logging.getLogger("pqbot.logger")
    logger.debug(
        "Logging configured: level=%s, file=%s, json=%s, redact=%s",
        level, log_file or "none", json_format, redact_secrets,
    )
