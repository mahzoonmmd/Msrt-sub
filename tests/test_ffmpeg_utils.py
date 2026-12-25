"""Unit and integration tests for FFmpeg/FFprobe validation, error handling, cancellation, and Unicode paths."""
from __future__ import annotations

import json
import math
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

import app.ffmpeg_utils as ff
from app.ffmpeg_utils import (
    FfmpegNotFoundError,
    MediaValidationError,
    ProcessCancelledError,
    extract_and_split_audio,
    get_audio_duration_seconds,
    probe_media,
    split_audio_fixed_chunks,
)


def test_missing_media_file_raises_validation_error(tmp_path: Path):
    with pytest.raises(MediaValidationError):
        probe_media(tmp_path / "does_not_exist.mp4")


def test_missing_ffmpeg_raises_clear_error(tmp_path: Path):
    dummy = tmp_path / "x.mp4"
    dummy.write_bytes(b"0000")
    with patch.object(ff, "_find_binary", return_value=None):
        with pytest.raises(FfmpegNotFoundError):
            probe_media(dummy)


def test_split_audio_does_not_silently_treat_ffprobe_failure_as_short_file(tmp_path: Path):
    audio = tmp_path / "audio.mp3"
    audio.write_bytes(b"not-real-mp3")
    with patch.object(ff, "_find_binary", return_value=None):
        with pytest.raises(FfmpegNotFoundError):
            split_audio_fixed_chunks(audio)


@pytest.mark.parametrize("bad_chunk", [0, -10, 0.5, 5000, float("nan"), float("inf"), True, False, "600"])
def test_invalid_chunk_seconds_rejected(tmp_path: Path, bad_chunk):
    dummy = tmp_path / "v.mp4"
    dummy.write_bytes(b"000")
    with pytest.raises(ValueError):
        extract_and_split_audio(dummy, tmp_path / "out", chunk_seconds=bad_chunk)  # type: ignore[arg-type]


@pytest.mark.parametrize("bad_duration", ["0", "-5.2", "NaN", "inf", "-inf"])
def test_invalid_duration_metadata_rejected(tmp_path: Path, bad_duration: str):
    dummy = tmp_path / "v.mp4"
    dummy.write_bytes(b"000")
    fake_probe_json = json.dumps({
        "streams": [{"codec_type": "audio", "duration": bad_duration}],
        "format": {"duration": bad_duration},
    }).encode("utf-8")
    with patch.object(ff, "_require_ffprobe_bin", return_value="ffprobe"), \
         patch.object(ff, "_run_subprocess", return_value=(0, fake_probe_json, b"")):
        with pytest.raises(MediaValidationError):
            probe_media(dummy)


@pytest.mark.integration
def test_video_without_audio_stream_rejected(synthetic_media_factory, tmp_path: Path):
    no_audio = synthetic_media_factory(name="no_audio.mp4", duration=2.0, with_audio=False)
    with pytest.raises(MediaValidationError, match="audio"):
        extract_and_split_audio(no_audio, tmp_path / "out")


@pytest.mark.integration
def test_corrupted_media_file_rejected(tmp_path: Path):
    corrupt = tmp_path / "corrupt.mp4"
    corrupt.write_bytes(b"definitely not a valid mp4 container" * 20)
    with pytest.raises(MediaValidationError):
        extract_and_split_audio(corrupt, tmp_path / "out")


@pytest.mark.integration
def test_unicode_persian_and_spaces_in_path(synthetic_media_factory, tmp_path: Path):
    nested = tmp_path / "پوشه تست with spaces" / "ویدیو فارسی ۱.mp4"
    nested.parent.mkdir(parents=True, exist_ok=True)
    src = synthetic_media_factory(name="tmp_src.mp4", duration=3.0)
    nested.write_bytes(src.read_bytes())

    chunks = extract_and_split_audio(nested, tmp_path / "خروجی تست", chunk_seconds=10.0)
    assert len(chunks) == 1
    assert chunks[0].path.exists()
    assert chunks[0].duration_seconds == pytest.approx(3.0, abs=0.2)


@pytest.mark.integration
def test_chunk_exceeding_max_inline_bytes_fails_and_cleans_up(synthetic_media_factory, tmp_path: Path):
    video = synthetic_media_factory(name="small.mp4", duration=4.0)
    out_dir = tmp_path / "out_limit"
    with pytest.raises(MediaValidationError, match="limit"):
        extract_and_split_audio(video, out_dir, chunk_seconds=10.0, max_chunk_bytes=1024)
    # Chunk directory must be cleaned up on failure.
    assert not (out_dir / "chunks").exists()


def test_subprocess_cancellation_terminates_process_and_cleans_tracking():
    """Cancel event must terminate a running subprocess quickly and leave no tracked processes."""
    cancel = threading.Event()
    started = threading.Event()

    def trigger_cancel():
        started.wait(timeout=2.0)
        time.sleep(0.1)
        cancel.set()

    t = threading.Thread(target=trigger_cancel, daemon=True)
    t.start()

    t0 = time.monotonic()
    started.set()
    with pytest.raises(ProcessCancelledError):
        ff._run_subprocess(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cancel_event=cancel,
            timeout=10.0,
        )
    elapsed = time.monotonic() - t0
    assert elapsed < 4.0
    assert len(ff._ACTIVE_PROCS) == 0


def test_subprocess_timeout_terminates_and_raises():
    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        ff._run_subprocess(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            timeout=0.3,
            inactivity_timeout=5.0,
        )
    assert time.monotonic() - t0 < 4.0
    assert len(ff._ACTIVE_PROCS) == 0


def test_bounded_stderr_does_not_grow_unbounded():
    """Noisy subprocess writing >200KB to stderr is bounded to MAX_STDERR_BYTES."""
    rc, _, stderr = ff._run_subprocess(
        [sys.executable, "-c", "import sys; sys.stderr.write('X' * 200000); sys.stderr.flush()"],
        timeout=10.0,
    )
    assert rc == 0
    assert len(stderr) <= ff.MAX_STDERR_BYTES


@pytest.mark.integration
def test_get_audio_duration_seconds_valid_file(synthetic_media_factory):
    video = synthetic_media_factory(name="dur.mp4", duration=3.0)
    dur = get_audio_duration_seconds(video)
    assert math.isfinite(dur)
    assert dur == pytest.approx(3.0, abs=0.25)


@pytest.mark.integration
def test_legacy_extract_audio_and_stream_copy_split(synthetic_media_factory, tmp_path: Path):
    video = synthetic_media_factory(name="legacy_split.mp4", duration=7.0)
    extracted = ff.extract_audio(video, tmp_path / "ext")
    assert extracted.exists() and extracted.stat().st_size > 0

    single = split_audio_fixed_chunks(extracted, chunk_seconds=30.0)
    assert single == [extracted]

    multi = split_audio_fixed_chunks(extracted, chunk_seconds=3.0)
    assert len(multi) >= 2
    assert all(p.exists() and p.stat().st_size > 0 for p in multi)


@pytest.mark.integration
def test_manifest_parser_falls_back_to_ffprobe_when_csv_times_missing(synthetic_media_factory, tmp_path: Path):
    video = synthetic_media_factory(name="fb.mp4", duration=3.0)
    audio = ff.extract_audio(video, tmp_path / "ext")
    manifest = tmp_path / "ext" / "bad.csv"
    manifest.write_text(f"{audio.name},N/A,N/A\n", encoding="utf-8")

    chunks = ff._parse_segment_manifest(manifest, tmp_path / "ext", audio_relative_offset=0.0)
    assert len(chunks) == 1
    assert chunks[0].start_seconds == pytest.approx(0.0)
    assert chunks[0].duration_seconds == pytest.approx(3.0, abs=0.25)


def test_terminate_active_processes_reaps_running_child():
    import subprocess as sp

    proc = sp.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    with ff._ACTIVE_PROCS_LOCK:
        ff._ACTIVE_PROCS.add(proc)
    try:
        ff.terminate_active_processes()
        assert proc.poll() is not None
    finally:
        with ff._ACTIVE_PROCS_LOCK:
            ff._ACTIVE_PROCS.discard(proc)

