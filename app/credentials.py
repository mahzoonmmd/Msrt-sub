"""
credentials.py
--------------
Secure OS-backed credential storage for the Gemini API key using `keyring`
(Windows Credential Manager on Windows, macOS Keychain on macOS).

Security guarantees:
  - API keys are never serialized to `settings.json`.
  - No silent fallback to plaintext storage when the OS credential backend
    is unavailable or locked — raises `CredentialStorageError` explicitly.
  - Legacy plaintext keys in `settings.json` are migrated using a verified
    read -> store -> read-back verify -> strip sequence that never deletes
    the legacy field unless secure storage is confirmed.
  - Note: removing a key from a JSON file prevents future plaintext reads
    but does not guarantee forensic erasure from disk blocks or historical
    OS backups.
"""
from __future__ import annotations

from typing import Optional, Protocol

SERVICE_NAME = "MSRT"
ACCOUNT_NAME = "gemini_api_key"


class CredentialStorageError(RuntimeError):
    """Raised when the OS credential store is unavailable or fails."""


class CredentialBackend(Protocol):
    def get_password(self, service_name: str, username: str) -> Optional[str]: ...
    def set_password(self, service_name: str, username: str, password: str) -> None: ...
    def delete_password(self, service_name: str, username: str) -> None: ...


class InMemoryCredentialBackend:
    """Deterministic in-memory backend for unit and headless CI tests."""

    def __init__(self, *, fail_on_read: bool = False, fail_on_write: bool = False, fail_on_delete: bool = False):
        self._store: dict[tuple[str, str], str] = {}
        self.fail_on_read = fail_on_read
        self.fail_on_write = fail_on_write
        self.fail_on_delete = fail_on_delete

    def get_password(self, service_name: str, username: str) -> Optional[str]:
        if self.fail_on_read:
            raise RuntimeError("Simulated keyring read failure")
        return self._store.get((service_name, username))

    def set_password(self, service_name: str, username: str, password: str) -> None:
        if self.fail_on_write:
            raise RuntimeError("Simulated keyring write failure")
        self._store[(service_name, username)] = password

    def delete_password(self, service_name: str, username: str) -> None:
        if self.fail_on_delete:
            raise RuntimeError("Simulated keyring delete failure")
        self._store.pop((service_name, username), None)


def _load_system_keyring_backend() -> CredentialBackend:
    try:
        import keyring
        from keyring.backends import fail as fail_backend
        from keyring.backends import null as null_backend
    except Exception as exc:
        raise CredentialStorageError(
            "Secure credential storage (`keyring`) is not available in this environment.\n"
            "ذخیره‌سازی امن کلید API (`keyring`) در این محیط در دسترس نیست."
        ) from exc

    backend = keyring.get_keyring()
    if isinstance(backend, (fail_backend.Keyring, null_backend.Keyring)):
        raise CredentialStorageError(
            "No secure OS credential backend is available (Windows Credential Manager / "
            "macOS Keychain / Secret Service). API key will not be stored in plaintext.\n"
            "هیچ مخزن امن سیستم‌عامل برای ذخیره کلید در دسترس نیست؛ کلید به‌صورت متن ساده ذخیره نمی‌شود."
        )
    return backend


class CredentialStore:
    """High-level API key store backed by the OS keyring (or an injected test backend)."""

    def __init__(
        self,
        backend: Optional[CredentialBackend] = None,
        *,
        service_name: str = SERVICE_NAME,
        account_name: str = ACCOUNT_NAME,
    ) -> None:
        self._backend = backend
        self.service_name = service_name
        self.account_name = account_name

    def _get_backend(self) -> CredentialBackend:
        if self._backend is not None:
            return self._backend
        return _load_system_keyring_backend()

    def get_api_key(self) -> str:
        backend = self._get_backend()
        try:
            value = backend.get_password(self.service_name, self.account_name)
        except CredentialStorageError:
            raise
        except Exception as exc:
            raise CredentialStorageError(
                "Could not read the API key from the OS credential store.\n"
                "خواندن کلید API از مخزن امن سیستم‌عامل ممکن نشد."
            ) from exc
        return (value or "").strip()

    def set_api_key(self, api_key: str) -> None:
        cleaned = (api_key or "").strip()
        if not cleaned:
            self.delete_api_key()
            return

        backend = self._get_backend()
        try:
            backend.set_password(self.service_name, self.account_name, cleaned)
            verified = backend.get_password(self.service_name, self.account_name)
        except CredentialStorageError:
            raise
        except Exception as exc:
            raise CredentialStorageError(
                "Could not save the API key to the OS credential store.\n"
                "ذخیره کلید API در مخزن امن سیستم‌عامل ناموفق بود."
            ) from exc

        if (verified or "").strip() != cleaned:
            raise CredentialStorageError(
                "Credential store verification failed after saving the API key.\n"
                "تأیید ذخیره‌سازی امن کلید API ناموفق بود."
            )

    def delete_api_key(self) -> None:
        backend = self._get_backend()
        try:
            backend.delete_password(self.service_name, self.account_name)
        except CredentialStorageError:
            raise
        except Exception as exc:
            # Ignore "not found" errors from keyring backends on idempotent delete.
            if exc.__class__.__name__ == "PasswordDeleteError":
                return
            raise CredentialStorageError(
                "Could not remove the API key from the OS credential store.\n"
                "حذف کلید API از مخزن امن سیستم‌عامل ناموفق بود."
            ) from exc


_DEFAULT_STORE: Optional[CredentialStore] = None


def get_default_credential_store() -> CredentialStore:
    global _DEFAULT_STORE
    if _DEFAULT_STORE is None:
        _DEFAULT_STORE = CredentialStore()
    return _DEFAULT_STORE


def set_default_credential_store(store: Optional[CredentialStore]) -> None:
    """Allow tests (or custom deployments) to inject a deterministic credential store."""
    global _DEFAULT_STORE
    _DEFAULT_STORE = store
