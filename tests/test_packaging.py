"""Tests for packaging verification helpers and deterministic CLI smoke test."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import build_macos
import build_windows


def test_macos_otool_detects_homebrew_dynamic_dependencies(tmp_path: Path):
    fake_otool_homebrew = (
        "/path/ffmpeg:\n"
        "\t/opt/homebrew/opt/libavcodec/lib/libavcodec.61.dylib (compatibility version 61.0.0)\n"
        "\t/usr/lib/libSystem.B.dylib (compatibility version 1.0.0)\n"
        "\t/System/Library/Frameworks/AudioToolbox.framework/Versions/A/AudioToolbox\n"
    )
    mock_proc = MagicMock(returncode=0, stdout=fake_otool_homebrew, stderr="")
    with patch("subprocess.run", return_value=mock_proc):
        external = build_macos.inspect_non_system_dylibs(tmp_path / "ffmpeg")
    assert external == ["/opt/homebrew/opt/libavcodec/lib/libavcodec.61.dylib"]


def test_macos_otool_accepts_standalone_static_binary(tmp_path: Path):
    fake_otool_static = (
        "/path/ffmpeg:\n"
        "\t/usr/lib/libSystem.B.dylib (compatibility version 1.0.0)\n"
        "\t/System/Library/Frameworks/CoreFoundation.framework/Versions/A/CoreFoundation\n"
    )
    mock_proc = MagicMock(returncode=0, stdout=fake_otool_static, stderr="")
    with patch("subprocess.run", return_value=mock_proc):
        external = build_macos.inspect_non_system_dylibs(tmp_path / "ffmpeg")
    assert external == []


def test_windows_build_ensure_prereqs_reports_missing_ffmpeg(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(build_windows, "RESOURCES", tmp_path)
    assert build_windows.ensure_prereqs() is False


def test_cli_smoke_test_exits_zero():
    proc = subprocess.run(
        [sys.executable, "main.py", "--smoke-test"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={"QT_QPA_PLATFORM": "offscreen", **dict(__import__("os").environ)},
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="ignore")
    assert "MSRT smoke test OK" in proc.stdout.decode("utf-8", errors="ignore")
