"""
config.py
---------
Application paths, persisted non-secret settings (theme, language,
words-per-line, onboarding state), secure credential delegation, and the
thread-safe local 24-hour token-usage counter.

All persistent data lives under the user's per-OS application data folder:
  - Windows: %LOCALAPPDATA%\\MSRT
  - macOS:   ~/Library/Application Support/MSRT
  - Other:   ~/.msrt

Security & persistence guarantees:
  - `api_key` is stored exclusively in the OS credential store via
    `app.credentials` and is never written to `settings.json`.
  - Legacy plaintext `api_key` values found in `settings.json` are
    migrated to the OS credential store, verified by read-back, and only
    then stripped from `settings.json`.
  - JSON writes use atomic temp-file + `os.replace`.
  - `UsageTracker` is thread-safe (`RLock`) and records local app token
    consumption reported by Gemini API responses; it is an approximate
    local meter and does not reflect official Google account quotas or
    billing schedules.
"""
from __future__ import annotations

import math
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from app.credentials import (
    CredentialStorageError,
    CredentialStore,
    get_default_credential_store,
)
from app.storage import (
    StorageError,
    atomic_write_json,
    load_json_safe,
    quarantine_corrupted_file,
)

APP_NAME = "MSRT"
SETTINGS_SCHEMA_VERSION = 1
USAGE_SCHEMA_VERSION = 1
USAGE_WINDOW_SECONDS = 24 * 3600


def get_app_dir(*, create: bool = True) -> Path:
    """Return (and optionally create) the per-user data directory for the app."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        root = Path(base) / APP_NAME
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support" / APP_NAME
    else:
        root = Path.home() / f".{APP_NAME.lower()}"
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root


def get_logs_dir(*, create: bool = True) -> Path:
    """Return the platform-appropriate writable directory for application logs."""
    if sys.platform == "darwin":
        logs = Path.home() / "Library" / "Logs" / APP_NAME
    else:
        logs = get_app_dir(create=create) / "logs"
    if create:
        logs.mkdir(parents=True, exist_ok=True)
    return logs


def get_resource_path(relative: str) -> Path:
    """
    Resolve a bundled resource (e.g. ffmpeg, icons) whether running from
    source or from a PyInstaller-frozen executable.
    """
    if getattr(sys, "frozen", False):
        base = Path(sys._MEIPASS)  # type: ignore[attr-defined]
    else:
        base = Path(__file__).resolve().parent.parent
    return base / relative


# Keep path constants without side-effecting disk creation on module import.
SETTINGS_FILE = get_app_dir(create=False) / "settings.json"
HISTORY_FILE = get_app_dir(create=False) / "history.json"
USAGE_FILE = get_app_dir(create=False) / "usage.json"

DEFAULT_SETTINGS: Dict[str, Any] = {
    "theme": "light",       # "dark" | "light"
    "language": "en",       # "fa" | "en"
    "words_per_line": 6,
    "onboarding_done": False,
}

_VALID_THEMES = frozenset({"dark", "light"})
_VALID_LANGS = frozenset({"fa", "en"})


@dataclass
class Settings:
    api_key: str = ""
    theme: str = "light"
    language: str = "en"
    words_per_line: int = 6
    onboarding_done: bool = False
    # Non-persisted runtime diagnostics & forward-compatible extra fields
    load_warning: Optional[str] = field(default=None, repr=False, compare=False)
    credential_error: Optional[str] = field(default=None, repr=False, compare=False)
    _extra_fields: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def _coerce_fields(cls, data: Dict[str, Any]) -> Dict[str, Any]:
        theme = data.get("theme", DEFAULT_SETTINGS["theme"])
        if theme not in _VALID_THEMES:
            theme = DEFAULT_SETTINGS["theme"]

        language = data.get("language", DEFAULT_SETTINGS["language"])
        if language not in _VALID_LANGS:
            language = DEFAULT_SETTINGS["language"]

        raw_wpl = data.get("words_per_line", DEFAULT_SETTINGS["words_per_line"])
        if isinstance(raw_wpl, bool) or not isinstance(raw_wpl, (int, float)):
            words_per_line = DEFAULT_SETTINGS["words_per_line"]
        else:
            words_per_line = max(1, min(10, int(raw_wpl)))

        raw_onb = data.get("onboarding_done", DEFAULT_SETTINGS["onboarding_done"])
        onboarding_done = raw_onb if isinstance(raw_onb, bool) else bool(raw_onb)

        return {
            "theme": theme,
            "language": language,
            "words_per_line": words_per_line,
            "onboarding_done": onboarding_done,
        }

    @classmethod
    def load(cls, credential_store: Optional[CredentialStore] = None) -> "Settings":
        store = credential_store or get_default_credential_store()
        raw_data, load_err = load_json_safe(SETTINGS_FILE)

        warning: Optional[str] = load_err
        cred_err: Optional[str] = None
        legacy_key: str = ""
        coerced = dict(DEFAULT_SETTINGS)
        extra_fields: Dict[str, Any] = {}
        should_rewrite_stripped = False

        if raw_data is not None:
            if not isinstance(raw_data, dict):
                warning = f"Invalid settings structure in '{SETTINGS_FILE.name}'; using defaults without overwriting file."
            else:
                schema_ver = raw_data.get("schema_version")
                if isinstance(schema_ver, int) and schema_ver > SETTINGS_SCHEMA_VERSION:
                    warning = (
                        f"Settings file uses newer schema version {schema_ver} "
                        f"(supported: {SETTINGS_SCHEMA_VERSION}); loading compatible fields."
                    )
                coerced = cls._coerce_fields(raw_data)
                known = {"schema_version", "api_key", *DEFAULT_SETTINGS.keys()}
                extra_fields = {k: v for k, v in raw_data.items() if k not in known}

                if "api_key" in raw_data:
                    raw_legacy = raw_data.get("api_key")
                    if isinstance(raw_legacy, str) and raw_legacy.strip():
                        legacy_key = raw_legacy.strip()
                    else:
                        # Empty/null legacy api_key field can be safely stripped.
                        should_rewrite_stripped = True

        # Load credential from OS keyring; migrate legacy plaintext key safely if present.
        api_key = ""
        try:
            stored_key = store.get_api_key()
            if legacy_key:
                # 1. Store legacy key securely (unless keyring already holds a key)
                target_key = stored_key or legacy_key
                if not stored_key:
                    store.set_api_key(legacy_key)
                # 2. Verify secure storage succeeded before touching settings.json
                verified = store.get_api_key()
                if verified == target_key:
                    api_key = verified
                    should_rewrite_stripped = True
                else:
                    api_key = legacy_key
                    cred_err = "Credential migration verification failed; legacy key retained until retry."
            else:
                api_key = stored_key
        except CredentialStorageError as exc:
            cred_err = str(exc)
            # If migration failed, preserve legacy key in memory and DO NOT strip settings.json.
            if legacy_key:
                api_key = legacy_key

        settings = cls(
            api_key=api_key,
            theme=coerced["theme"],
            language=coerced["language"],
            words_per_line=coerced["words_per_line"],
            onboarding_done=coerced["onboarding_done"],
            load_warning=warning,
            credential_error=cred_err,
            _extra_fields=extra_fields,
        )

        # Strip legacy plaintext field ONLY after verified migration and when file was valid JSON.
        if should_rewrite_stripped and load_err is None:
            try:
                settings.save()
            except StorageError as exc:
                settings.load_warning = f"Migrated API key securely, but could not clean legacy field: {exc}"

        return settings

    def save(self) -> None:
        """Persist non-secret settings atomically. Never serializes `api_key`."""
        payload: Dict[str, Any] = {
            **self._extra_fields,
            "schema_version": SETTINGS_SCHEMA_VERSION,
            "theme": self.theme if self.theme in _VALID_THEMES else DEFAULT_SETTINGS["theme"],
            "language": self.language if self.language in _VALID_LANGS else DEFAULT_SETTINGS["language"],
            "words_per_line": max(1, min(10, int(self.words_per_line))),
            "onboarding_done": bool(self.onboarding_done),
        }
        payload.pop("api_key", None)
        atomic_write_json(SETTINGS_FILE, payload, indent=2)

    def save_api_key(
        self,
        api_key: str,
        credential_store: Optional[CredentialStore] = None,
    ) -> None:
        """Store or remove the API key via the OS credential store (never plaintext)."""
        store = credential_store or get_default_credential_store()
        cleaned = (api_key or "").strip()
        if cleaned:
            store.set_api_key(cleaned)
        else:
            store.delete_api_key()
        self.api_key = cleaned
        self.credential_error = None

    def delete_api_key(self, credential_store: Optional[CredentialStore] = None) -> None:
        self.save_api_key("", credential_store=credential_store)


@dataclass(frozen=True)
class UsageSnapshot:
    tokens_used: int
    seconds_until_reset: int
    window_start: float


class UsageTracker:
    """
    Thread-safe tracker for local application token consumption reported by
    Gemini API responses, with a rolling local 24-hour reset window.
    """

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._lock = threading.RLock()
        self._clock = clock
        self._data: Dict[str, Any] = {
            "schema_version": USAGE_SCHEMA_VERSION,
            "tokens_used": 0,
            "window_start": self._clock(),
        }
        self._last_mtime_ns: Optional[int] = None
        self._corrupted_on_load: bool = False
        self.load_warning: Optional[str] = None
        self._load(force=True)

    def _validate_loaded(self, raw: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(raw, dict):
            return None
        tokens = raw.get("tokens_used", 0)
        window_start = raw.get("window_start")
        if isinstance(tokens, bool) or not isinstance(tokens, (int, float)) or not math.isfinite(tokens) or tokens < 0:
            return None
        if (
            isinstance(window_start, bool)
            or not isinstance(window_start, (int, float))
            or not math.isfinite(window_start)
            or window_start < 0
        ):
            return None
        return {
            "schema_version": USAGE_SCHEMA_VERSION,
            "tokens_used": int(tokens),
            "window_start": float(window_start),
        }

    def _file_mtime_ns(self) -> Optional[int]:
        try:
            return USAGE_FILE.stat().st_mtime_ns
        except OSError:
            return None

    def _load(self, *, force: bool = False) -> None:
        with self._lock:
            mtime = self._file_mtime_ns()
            if not force and mtime is not None and mtime == self._last_mtime_ns:
                self._maybe_reset(persist=False)
                return

            raw, err = load_json_safe(USAGE_FILE)
            if err is not None:
                self.load_warning = err
                self._corrupted_on_load = True
                return

            if raw is not None:
                validated = self._validate_loaded(raw)
                if validated is None:
                    self.load_warning = f"Invalid usage metadata in '{USAGE_FILE.name}'."
                    self._corrupted_on_load = True
                    return
                self._data = validated
                self._last_mtime_ns = mtime
                self._corrupted_on_load = False
                self.load_warning = None

            self._maybe_reset(persist=raw is not None)

    def _save(self) -> None:
        if self._corrupted_on_load:
            quarantine_corrupted_file(USAGE_FILE)
            self._corrupted_on_load = False
        atomic_write_json(USAGE_FILE, self._data, indent=2)
        self._last_mtime_ns = self._file_mtime_ns()

    def _maybe_reset(self, *, persist: bool = True) -> bool:
        now = self._clock()
        window_start = float(self._data.get("window_start", 0.0))
        if now - window_start >= USAGE_WINDOW_SECONDS or now < window_start:
            self._data = {
                "schema_version": USAGE_SCHEMA_VERSION,
                "tokens_used": 0,
                "window_start": now,
            }
            if persist:
                try:
                    self._save()
                except StorageError:
                    pass
            return True
        return False

    def refresh(self) -> None:
        """Reload usage data from disk if modified externally."""
        self._load(force=False)

    def reset(self) -> None:
        """Explicitly reset the local 24-hour counter."""
        with self._lock:
            self._data = {
                "schema_version": USAGE_SCHEMA_VERSION,
                "tokens_used": 0,
                "window_start": self._clock(),
            }
            self._save()

    def add(self, tokens: int) -> None:
        """Thread-safely increment local token usage and persist atomically."""
        if isinstance(tokens, bool) or not isinstance(tokens, (int, float)):
            raise ValueError(f"Token count must be a non-negative integer, got {tokens!r}")
        if not math.isfinite(tokens) or tokens < 0:
            raise ValueError(f"Token count cannot be negative or non-finite, got {tokens!r}")
        increment = int(tokens)
        if increment == 0:
            return
        with self._lock:
            self._maybe_reset(persist=False)
            self._data["tokens_used"] = int(self._data.get("tokens_used", 0)) + increment
            self._save()

    def snapshot(self) -> UsageSnapshot:
        """Return a consistent point-in-time view of local usage state."""
        with self._lock:
            self._maybe_reset(persist=USAGE_FILE.exists())
            now = self._clock()
            ws = float(self._data.get("window_start", now))
            elapsed = max(0.0, now - ws)
            remaining = max(0, int(USAGE_WINDOW_SECONDS - elapsed))
            return UsageSnapshot(
                tokens_used=int(self._data.get("tokens_used", 0)),
                seconds_until_reset=remaining,
                window_start=ws,
            )

    @property
    def tokens_used(self) -> int:
        return self.snapshot().tokens_used

    @property
    def seconds_until_reset(self) -> int:
        return self.snapshot().seconds_until_reset
