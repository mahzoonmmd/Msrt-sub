"""Shared pytest fixtures for MSRT automated test suite.

All default tests run offline without real Gemini API keys, real OS
keychains, or private user media.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

# Ensure Qt tests work headlessly on Windows, macOS, and Linux CI.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def has_ffmpeg() -> bool:
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


@pytest.fixture(autouse=True)
def isolated_credential_store():
    """Never touch the host OS credential manager / Keychain during automated tests."""
    from app.credentials import (
        CredentialStore,
        InMemoryCredentialBackend,
        set_default_credential_store,
    )

    backend = InMemoryCredentialBackend()
    store = CredentialStore(backend=backend)
    set_default_credential_store(store)
    yield store
    set_default_credential_store(None)


@pytest.fixture
def isolated_app_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect MSRT persistence files into an isolated temporary directory."""
    import app.config as config_mod
    import app.history as history_mod

    app_dir = tmp_path / "msrt_appdata"
    app_dir.mkdir(parents=True, exist_ok=True)

    settings_file = app_dir / "settings.json"
    history_file = app_dir / "history.json"
    usage_file = app_dir / "usage.json"

    monkeypatch.setattr(config_mod, "SETTINGS_FILE", settings_file, raising=False)
    monkeypatch.setattr(config_mod, "HISTORY_FILE", history_file, raising=False)
    monkeypatch.setattr(config_mod, "USAGE_FILE", usage_file, raising=False)
    monkeypatch.setattr(history_mod, "HISTORY_FILE", history_file, raising=False)

    if hasattr(config_mod, "get_app_dir"):
        monkeypatch.setattr(config_mod, "get_app_dir", lambda create=True: app_dir)

    return app_dir


@pytest.fixture
def synthetic_media_factory(tmp_path: Path):
    """Generate small synthetic audio/video files using real FFmpeg."""
    if not has_ffmpeg():
        pytest.skip("ffmpeg/ffprobe not available on PATH")

    def _make_video(
        name: str = "sample.mp4",
        duration: float = 3.0,
        with_audio: bool = True,
        audio_freq: int = 440,
        silent: bool = False,
        start_offset: float = 0.0,
    ) -> Path:
        out = tmp_path / name
        out.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"color=c=black:s=64x64:r=2:d={duration}",
        ]
        if with_audio:
            if silent:
                audio_src = "anullsrc=r=44100:cl=stereo"
            else:
                audio_src = f"sine=frequency={audio_freq}:sample_rate=44100:duration={duration}"
            cmd += ["-f", "lavfi", "-t", str(duration), "-i", audio_src]
            if start_offset > 0:
                cmd += ["-output_ts_offset", str(start_offset)]
            cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", str(out)]
        else:
            cmd += ["-c:v", "libx264", "-preset", "ultrafast", "-an", str(out)]

        proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="ignore")
        return out

    return _make_video
