"""Tests for atomic persistence, settings schema validation, unknown fields, and fault injection."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from hypothesis import given, settings as hyp_settings, strategies as st
import pytest

from app.config import SETTINGS_SCHEMA_VERSION, Settings
from app.storage import StorageError, atomic_write_json


def test_settings_never_serialize_api_key_to_disk(isolated_app_dir: Path):
    s = Settings(api_key="AIzaSuperSecret", theme="dark", language="fa", words_per_line=4, onboarding_done=True)
    s.save()
    raw = (isolated_app_dir / "settings.json").read_text(encoding="utf-8")
    data = json.loads(raw)
    assert "api_key" not in data
    assert "AIzaSuperSecret" not in raw
    assert data["schema_version"] == SETTINGS_SCHEMA_VERSION
    assert data["theme"] == "dark"
    assert data["language"] == "fa"
    assert data["words_per_line"] == 4
    assert data["onboarding_done"] is True


def test_settings_preserves_unknown_fields_and_coerces_invalid_types(isolated_app_dir: Path):
    settings_file = isolated_app_dir / "settings.json"
    settings_file.write_text(
        json.dumps({
            "schema_version": 99,
            "theme": "purple-neon",       # invalid -> default "light"
            "language": "xx",             # invalid -> default "en"
            "words_per_line": 999,        # out of range -> clamped to 10
            "onboarding_done": True,
            "future_feature_flag": "keep-me",
        }),
        encoding="utf-8",
    )
    loaded = Settings.load()
    assert loaded.theme == "light"
    assert loaded.language == "en"
    assert loaded.words_per_line == 10
    assert loaded.onboarding_done is True
    assert loaded.load_warning is not None and "99" in loaded.load_warning

    loaded.save()
    saved = json.loads(settings_file.read_text(encoding="utf-8"))
    assert saved["future_feature_flag"] == "keep-me"


def test_corrupted_settings_json_not_silently_overwritten_on_load(isolated_app_dir: Path):
    settings_file = isolated_app_dir / "settings.json"
    corrupt_raw = "{broken json content"
    settings_file.write_text(corrupt_raw, encoding="utf-8")

    loaded = Settings.load()
    assert loaded.load_warning is not None
    # Original corrupted file must NOT be wiped on load.
    assert settings_file.read_text(encoding="utf-8") == corrupt_raw


def test_settings_json_with_utf8_bom_loads_cleanly(isolated_app_dir: Path):
    settings_file = isolated_app_dir / "settings.json"
    settings_file.write_bytes(
        json.dumps({"theme": "dark", "language": "fa", "onboarding_done": True}).encode("utf-8-sig")
    )
    loaded = Settings.load()
    assert loaded.load_warning is None
    assert loaded.theme == "dark"
    assert loaded.language == "fa"
    assert loaded.onboarding_done is True


def test_atomic_write_failed_replace_preserves_existing_file_and_cleans_temp(tmp_path: Path):
    target = tmp_path / "data.json"
    target.write_text('{"good": true}', encoding="utf-8")

    with patch("os.replace", side_effect=PermissionError("access denied")):
        with pytest.raises(StorageError):
            atomic_write_json(target, {"good": False})

    # Original file is completely intact and no leftover .tmp files remain.
    assert json.loads(target.read_text(encoding="utf-8")) == {"good": True}
    leftovers = list(tmp_path.glob("*.tmp"))
    assert leftovers == []


def test_atomic_write_disk_full_preserves_existing_file(tmp_path: Path):
    target = tmp_path / "data.json"
    target.write_text('{"v": 1}', encoding="utf-8")

    with patch("tempfile.NamedTemporaryFile", side_effect=OSError(28, "No space left on device")):
        with pytest.raises(StorageError):
            atomic_write_json(target, {"v": 2})

    assert json.loads(target.read_text(encoding="utf-8")) == {"v": 1}


@hyp_settings(max_examples=50, deadline=None)
@given(
    st.dictionaries(
        keys=st.text(min_size=1, max_size=15),
        values=st.one_of(st.integers(), st.booleans(), st.text(max_size=20), st.none()),
        max_size=10,
    )
)
def test_property_settings_coercion_always_produces_valid_settings(raw_dict: dict):
    coerced = Settings._coerce_fields(raw_dict)
    assert coerced["theme"] in ("dark", "light")
    assert coerced["language"] in ("fa", "en")
    assert 1 <= coerced["words_per_line"] <= 10
    assert isinstance(coerced["onboarding_done"], bool)
