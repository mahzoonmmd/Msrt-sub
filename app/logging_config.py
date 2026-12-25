"""
logging_config.py
-----------------
Centralized, sanitized, size-bounded logging for MSRT.

Privacy & safety rules enforced automatically by `RedactingFilter`:
  - Redacts Gemini / Google API keys (`AIza...`), `x-goog-api-key` headers,
    `Bearer` tokens, and long Base64 blobs before writing any log record.
  - Bounds total log storage using `RotatingFileHandler` (default: 4 x 1 MiB
    = 4 MiB maximum across rotated files).
  - Fails gracefully if the log directory is read-only so logging never
    breaks application startup.
"""
from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
from typing import Optional

from app.config import get_logs_dir

LOG_FILENAME = "msrt.log"
MAX_LOG_BYTES = 1 * 1024 * 1024  # 1 MiB per file
BACKUP_COUNT = 3                  # <= 4 MiB total bounded log storage

_API_KEY_RE = re.compile(r"(?:AIza|AQ\.)[0-9A-Za-z\-_.]{10,}")
_BEARER_RE = re.compile(r"(?i)Bearer\s+[A-Za-z0-9\-._~+/]+=*")
_HEADER_KEY_RE = re.compile(
    r"(?i)(x-goog-api-key|authorization)\s*[:=]\s*(?:Bearer\s+)?['\"]?[^\s'\",}]+['\"]?"
)
_BASE64_BLOB_RE = re.compile(r"[A-Za-z0-9+/=]{200,}")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")


def sanitize_log_text(text: str) -> str:
    """Scrub secrets, long Base64 payloads, and control chars from log text."""
    if not text:
        return ""
    cleaned = _API_KEY_RE.sub("[REDACTED_KEY]", text)
    cleaned = _BEARER_RE.sub("Bearer [REDACTED]", cleaned)
    cleaned = _HEADER_KEY_RE.sub(r"\1=[REDACTED]", cleaned)
    cleaned = _BASE64_BLOB_RE.sub("[REDACTED_B64]", cleaned)
    cleaned = _CTRL_RE.sub(" ", cleaned)
    return cleaned


class RedactingFilter(logging.Filter):
    """Sanitize formatted messages and exception text before emitting to handlers."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "job_id"):
            record.job_id = "-"
        try:
            rendered = record.getMessage()
            record.msg = sanitize_log_text(rendered)
            record.args = None
        except Exception:
            record.msg = sanitize_log_text(str(record.msg))
            record.args = None
        if record.exc_text:
            record.exc_text = sanitize_log_text(record.exc_text)
        return True


class _SafeFormatter(logging.Formatter):
    def formatException(self, ei) -> str:
        return sanitize_log_text(super().formatException(ei))


def get_logger(name: str, job_id: Optional[str] = None) -> logging.Logger | logging.LoggerAdapter:
    logger = logging.getLogger(name)
    if job_id:
        return logging.LoggerAdapter(logger, {"job_id": job_id})
    return logger


def configure_logging(
    *,
    log_dir: Optional[Path] = None,
    debug: Optional[bool] = None,
) -> Optional[Path]:
    """
    Configure rotating file logging for the `msrt` logger hierarchy.
    Returns the active log file path, or `None` if file logging could not be
    initialized (e.g., unwritable directory).
    """
    if debug is None:
        debug = os.environ.get("MSRT_DEBUG", "").strip().lower() in ("1", "true", "yes", "debug")

    level = logging.DEBUG if debug else logging.INFO
    root_logger = logging.getLogger("msrt")
    root_logger.setLevel(level)
    root_logger.propagate = False

    # Close and clear existing handlers to remain idempotent across re-configuration.
    for existing in list(root_logger.handlers):
        root_logger.removeHandler(existing)
        try:
            existing.close()
        except Exception:
            pass

    fmt = _SafeFormatter(
        fmt="%(asctime)s %(levelname)-7s [%(name)s] [job=%(job_id)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    redactor = RedactingFilter()

    try:
        target_dir = Path(log_dir) if log_dir is not None else get_logs_dir(create=True)
        target_dir.mkdir(parents=True, exist_ok=True)
        log_path = target_dir / LOG_FILENAME
        handler = RotatingFileHandler(
            str(log_path),
            maxBytes=MAX_LOG_BYTES,
            backupCount=BACKUP_COUNT,
            encoding="utf-8",
            delay=True,
        )
        handler.setLevel(level)
        handler.setFormatter(fmt)
        handler.addFilter(redactor)
        root_logger.addHandler(handler)
        return log_path
    except OSError:
        # Never block app startup if log folder cannot be written.
        null_handler = logging.NullHandler()
        root_logger.addHandler(null_handler)
        return None
