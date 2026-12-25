"""Tests for secure OS credential storage and verified legacy API key migration."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from app.config import Settings
from app.credentials import (
    CredentialStorageError,
    CredentialStore,
    InMemoryCredentialBackend,
    _load_system_keyring_backend,
)


def test_credential_store_set_get_update_delete():
    backend = InMemoryCredentialBackend()
    store = CredentialStore(backend=backend)
    assert store.get_api_key() == ""

    store.set_api_key("  AIzaTestKey123  ")
    assert store.get_api_key() == "AIzaTestKey123"

    store.set_api_key("AIzaUpdatedKey456")
    assert store.get_api_key() == "AIzaUpdatedKey456"

    store.delete_api_key()
    assert store.get_api_key() == ""


def test_credential_store_rejects_verification_mismatch():
    class LyingBackend:
        def get_password(self, service, user):
            return "wrong-value"

        def set_password(self, service, user, pw):
            pass

        def delete_password(self, service, user):
            pass

    store = CredentialStore(backend=LyingBackend())
    with pytest.raises(CredentialStorageError, match="verification"):
        store.set_api_key("AIzaRealKey")


def test_credential_store_raises_on_backend_errors_no_silent_fallback(isolated_app_dir: Path):
    failing_backend = InMemoryCredentialBackend(fail_on_write=True)
    store = CredentialStore(backend=failing_backend)
    settings = Settings()
    with pytest.raises(CredentialStorageError):
        settings.save_api_key("AIzaSecretShouldNotLeak", credential_store=store)

    assert settings.api_key == ""
    settings.save()
    saved_text = (isolated_app_dir / "settings.json").read_text(encoding="utf-8")
    assert "AIzaSecretShouldNotLeak" not in saved_text
    assert '"api_key"' not in saved_text


def test_fail_keyring_backend_rejected():
    from keyring.backends import fail as fail_backend

    with patch("keyring.get_keyring", return_value=fail_backend.Keyring()):
        with pytest.raises(CredentialStorageError, match="plaintext"):
            _load_system_keyring_backend()


def test_legacy_plaintext_migration_verified_and_idempotent(isolated_app_dir: Path):
    settings_path = isolated_app_dir / "settings.json"
    settings_path.write_text(
        json.dumps({"api_key": "AIzaLegacyKey999", "theme": "dark", "language": "fa"}),
        encoding="utf-8",
    )

    backend = InMemoryCredentialBackend()
    store = CredentialStore(backend=backend)

    # First load migrates key to credential store and strips plaintext field from settings.json.
    loaded = Settings.load(credential_store=store)
    assert loaded.api_key == "AIzaLegacyKey999"
    assert loaded.theme == "dark"
    assert loaded.language == "fa"
    assert loaded.credential_error is None
    assert store.get_api_key() == "AIzaLegacyKey999"

    persisted = json.loads(settings_path.read_text(encoding="utf-8"))
    assert "api_key" not in persisted
    assert "AIzaLegacyKey999" not in settings_path.read_text(encoding="utf-8")

    # Repeated load is safe and idempotent.
    loaded_again = Settings.load(credential_store=store)
    assert loaded_again.api_key == "AIzaLegacyKey999"
    assert loaded_again.theme == "dark"


def test_failed_migration_preserves_legacy_key_without_data_loss(isolated_app_dir: Path):
    settings_path = isolated_app_dir / "settings.json"
    settings_path.write_text(
        json.dumps({"api_key": "AIzaLegacyPreserve", "theme": "light"}),
        encoding="utf-8",
    )

    failing_store = CredentialStore(backend=InMemoryCredentialBackend(fail_on_write=True))
    loaded = Settings.load(credential_store=failing_store)

    # Key remains available in memory AND legacy field was NOT deleted from disk!
    assert loaded.api_key == "AIzaLegacyPreserve"
    assert loaded.credential_error is not None
    persisted = json.loads(settings_path.read_text(encoding="utf-8"))
    assert persisted["api_key"] == "AIzaLegacyPreserve"


def test_credential_store_read_delete_errors_and_empty_set_deletes():
    backend = InMemoryCredentialBackend()
    store = CredentialStore(backend=backend)
    store.set_api_key("AIzaTemp")
    # Setting whitespace-only key deletes existing credential cleanly.
    store.set_api_key("   ")
    assert store.get_api_key() == ""

    read_fail = CredentialStore(backend=InMemoryCredentialBackend(fail_on_read=True))
    with pytest.raises(CredentialStorageError):
        read_fail.get_api_key()

    del_fail = CredentialStore(backend=InMemoryCredentialBackend(fail_on_delete=True))
    with pytest.raises(CredentialStorageError):
        del_fail.delete_api_key()

    class PasswordDeleteError(Exception):
        pass

    class MissingOnDeleteBackend(InMemoryCredentialBackend):
        def delete_password(self, service_name: str, username: str) -> None:
            raise PasswordDeleteError("not found")

    # Idempotent delete ignores PasswordDeleteError cleanly.
    CredentialStore(backend=MissingOnDeleteBackend()).delete_api_key()

