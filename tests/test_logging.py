"""Tests for sanitized rotating logging and secret redaction."""
from __future__ import annotations

import logging
from pathlib import Path

from app.logging_config import (
    BACKUP_COUNT,
    MAX_LOG_BYTES,
    configure_logging,
    get_logger,
    sanitize_log_text,
)


def test_sanitize_log_text_redacts_keys_headers_bearer_and_base64():
    raw = (
        "Error with AIzaSySuperSecretKey1234567890 "
        "and AQ.FakeTestKeyPrefix1234567890 "
        "x-goog-api-key: my-secret-header "
        "Authorization=Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig "
        "blob=" + ("A" * 260)
    )
    cleaned = sanitize_log_text(raw)
    assert "AIzaSySuperSecretKey" not in cleaned
    assert "AQ.FakeTestKeyPrefix" not in cleaned
    assert "my-secret-header" not in cleaned
    assert "eyJhbGciOiJIUzI1NiJ9" not in cleaned
    assert ("A" * 200) not in cleaned
    assert "[REDACTED_KEY]" in cleaned
    assert "[REDACTED]" in cleaned
    assert "[REDACTED_B64]" in cleaned


def test_configure_logging_writes_rotating_sanitized_logs_with_job_id(tmp_path: Path):
    log_path = configure_logging(log_dir=tmp_path, debug=True)
    assert log_path is not None
    assert log_path == tmp_path / "msrt.log"

    root = logging.getLogger("msrt")
    assert len(root.handlers) == 1
    handler = root.handlers[0]
    assert handler.maxBytes == MAX_LOG_BYTES
    assert handler.backupCount == BACKUP_COUNT

    job_log = get_logger("msrt.test", job_id="job123")
    job_log.info("Starting request with AIzaLeakShouldNotAppear99999")
    try:
        raise RuntimeError("boom x-goog-api-key=secret-header-val")
    except RuntimeError:
        job_log.exception("Caught failure")

    for h in root.handlers:
        h.flush()

    contents = log_path.read_text(encoding="utf-8")
    assert "[job=job123]" in contents
    assert "AIzaLeakShouldNotAppear99999" not in contents
    assert "secret-header-val" not in contents
    assert "[REDACTED_KEY]" in contents
    assert "Caught failure" in contents

    # Clean up file handlers so tmp_path deletes cleanly on Windows.
    for h in list(root.handlers):
        root.removeHandler(h)
        h.close()


def test_configure_logging_handles_unwritable_dir_gracefully(tmp_path: Path):
    assert sanitize_log_text("") == ""
    # Passing a file path as log_dir forces mkdir/handler OSError -> graceful NullHandler fallback.
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("file", encoding="utf-8")
    result = configure_logging(log_dir=blocker, debug=False)
    assert result is None
    root = logging.getLogger("msrt")
    assert any(isinstance(h, logging.NullHandler) for h in root.handlers)

