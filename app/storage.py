"""
storage.py
----------
Lightweight atomic JSON persistence helpers with safe error handling and
non-destructive corruption recovery.

Multi-instance note:
  MSRT is designed as a single-user desktop application. Atomic temp-file
  + `os.replace` writes prevent half-written/truncated JSON files on crash
  or concurrent access, though running multiple simultaneous instances
  editing settings/history at the exact same moment uses last-writer-wins
  semantics per file.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any, Optional, Tuple


class StorageError(OSError):
    """Raised when persistent application data cannot be safely written."""


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    """
    Write text to a temporary file in the same directory, flush + fsync it,
    and atomically replace `path`. Cleans up the temporary file on any failure
    while leaving an existing `path` untouched.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding=encoding,
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(content)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                # Some virtual/network filesystems do not support fsync on regular files.
                pass

        os.replace(str(tmp_path), str(target))
        tmp_path = None
    except OSError as exc:
        raise StorageError(f"Failed to persist '{target.name}': {exc}") from exc
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def atomic_write_json(path: Path, payload: Any, *, indent: Optional[int] = 2) -> None:
    """Serialize `payload` as UTF-8 JSON and atomically replace `path`."""
    serialized = json.dumps(
        payload,
        ensure_ascii=False,
        indent=indent,
        separators=(",", ":") if indent is None else None,
    )
    atomic_write_text(path, serialized, encoding="utf-8")


def load_json_safe(path: Path) -> Tuple[Optional[Any], Optional[str]]:
    """
    Read and parse a JSON file without modifying it on failure.

    Returns:
      - `(None, None)` if the file does not exist.
      - `(parsed_data, None)` on valid JSON.
      - `(None, error_message)` if unreadable or corrupted JSON.
    """
    target = Path(path)
    if not target.exists():
        return None, None
    try:
        raw = target.read_text(encoding="utf-8-sig")
    except OSError as exc:
        return None, f"Could not read '{target.name}': {exc}"
    try:
        return json.loads(raw), None
    except json.JSONDecodeError as exc:
        return None, f"Corrupted JSON in '{target.name}': {exc.msg} (line {exc.lineno})"


def quarantine_corrupted_file(path: Path) -> Optional[Path]:
    """
    Move a corrupted non-secret file aside with a timestamped `.corrupt`
    suffix so user data is preserved instead of silently overwritten.
    Never call this on files that might contain plaintext secrets.
    """
    target = Path(path)
    if not target.exists():
        return None
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dest = target.with_name(f"{target.name}.corrupt.{stamp}")
    counter = 1
    while dest.exists():
        dest = target.with_name(f"{target.name}.corrupt.{stamp}_{counter}")
        counter += 1
    try:
        os.replace(str(target), str(dest))
        return dest
    except OSError:
        return None
