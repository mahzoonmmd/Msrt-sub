"""
ffmpeg_utils.py
---------------
Wraps the bundled (or system) ffmpeg / ffprobe binaries to:
  1. Probe media files and verify they contain a valid audio stream and
     extract authoritative stream/container timing metadata.
  2. Extract and segment mono 16kHz 64kbps MP3 audio in a single pass
     using FFmpeg's `segment` muxer with a CSV manifest, recording the
     exact source timeline start/end of every chunk (preventing
     cumulative subtitle timestamp drift and eliminating redundant
     double-encoding).
  3. Support cooperative cancellation, bounded stderr capture, timeouts /
     inactivity watchdogs, and clean process termination on shutdown.

ffmpeg/ffprobe are resolved in this order:
  1. resources/ffmpeg(.exe) next to the app (bundled by build scripts)
  2. a system-wide binary already on PATH
  3. common Homebrew prefixes on macOS (GUI apps don't inherit shell PATH)
"""
from __future__ import annotations

import collections
import csv
import json
import math
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from app.config import get_resource_path
from app.logging_config import get_logger

_log = get_logger("msrt.ffmpeg")

CHUNK_SECONDS = 10 * 60  # 10 minutes
MIN_CHUNK_SECONDS = 1.0
MAX_CHUNK_SECONDS = 3600.0

# 14 MiB raw audio -> ~18.67 MiB Base64, safely under Gemini's conservative
# 20 MiB inline request payload threshold after JSON/prompt overhead.
MAX_INLINE_AUDIO_BYTES = 14 * 1024 * 1024

DEFAULT_FFPROBE_TIMEOUT = 30.0
DEFAULT_FFMPEG_TIMEOUT = 1800.0
DEFAULT_INACTIVITY_TIMEOUT = 180.0
TERMINATE_GRACE_SECONDS = 2.0
MAX_STDERR_BYTES = 32 * 1024

# Trailing encoder-flush fragments shorter than 150ms when multiple chunks
# exist (e.g., 24ms MP3 priming tail right past an exact chunk boundary)
# carry no speech and should not trigger a wasted API call.
TRAILING_PADDING_THRESHOLD_SECONDS = 0.15

_ACTIVE_PROCS_LOCK = threading.Lock()
_ACTIVE_PROCS: set[subprocess.Popen] = set()


class FfmpegNotFoundError(RuntimeError):
    """Raised when ffmpeg or ffprobe cannot be located or executed."""


class MediaValidationError(RuntimeError):
    """Raised when input media is missing, unreadable, corrupted, or lacks audio."""


class ProcessCancelledError(RuntimeError):
    """Raised when an FFmpeg/FFprobe subprocess is cancelled cooperatively."""


@dataclass(frozen=True)
class MediaInfo:
    has_audio: bool
    duration_seconds: Optional[float]
    format_start_seconds: float
    audio_start_seconds: float
    audio_relative_offset: float
    has_video: bool = False
    audio_codec: Optional[str] = None
    sample_rate: Optional[int] = None
    channels: Optional[int] = None


@dataclass(frozen=True)
class AudioChunk:
    index: int
    path: Path
    start_seconds: float
    end_seconds: float
    duration_seconds: float
    stream_start_offset: float = 0.0


def _creation_flags() -> int:
    if sys.platform == "win32":
        return subprocess.CREATE_NO_WINDOW  # type: ignore[attr-defined]
    return 0


def _find_binary(name_base: str) -> Optional[str]:
    """Look for `name_base`(.exe) bundled next to the app, then on PATH."""
    exe_name = f"{name_base}.exe" if sys.platform == "win32" else name_base

    bundled = get_resource_path(f"resources/{exe_name}")
    if bundled.exists():
        return str(bundled)

    on_path = shutil.which(exe_name) or shutil.which(name_base)
    if on_path:
        return on_path

    if sys.platform == "darwin":
        for prefix in ("/opt/homebrew/bin", "/usr/local/bin"):
            candidate = Path(prefix) / name_base
            if candidate.exists():
                return str(candidate)

    return None


def _ffmpeg_bin() -> str:
    found = _find_binary("ffmpeg")
    if not found:
        raise FfmpegNotFoundError(
            "FFmpeg not found. ffmpeg was not bundled with this build and is "
            "not on your system PATH. Install ffmpeg and add it to PATH, or "
            "place ffmpeg/ffprobe inside the 'resources' folder.\n"
            "فایل ffmpeg پیدا نشد. ffmpeg را نصب و به PATH اضافه کنید، یا "
            "فایل‌های ffmpeg و ffprobe را داخل پوشه‌ی resources قرار دهید."
        )
    return found


def _ffprobe_bin() -> Optional[str]:
    return _find_binary("ffprobe")


def _require_ffprobe_bin() -> str:
    found = _ffprobe_bin()
    if not found:
        raise FfmpegNotFoundError(
            "FFprobe not found. ffprobe is required to validate media streams "
            "and audio timelines. Place ffprobe alongside ffmpeg or add it to PATH.\n"
            "فایل ffprobe پیدا نشد. برای بررسی دقیق زمان‌بندی فایل صوتی به ffprobe "
            "نیاز است؛ آن را کنار ffmpeg یا در PATH سیستم قرار دهید."
        )
    return found


def _terminate_process(proc: subprocess.Popen, grace_seconds: float = TERMINATE_GRACE_SECONDS) -> None:
    """Gracefully terminate `proc`, escalating to kill after `grace_seconds`, and reap it."""
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except OSError:
        pass
    deadline = time.monotonic() + max(0.1, grace_seconds)
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=2.0)
    except Exception:
        pass


def terminate_active_processes() -> None:
    """Terminate and reap all currently tracked FFmpeg/FFprobe child processes."""
    with _ACTIVE_PROCS_LOCK:
        procs = list(_ACTIVE_PROCS)
    for proc in procs:
        _terminate_process(proc, grace_seconds=1.0)


class _BoundedStreamReader:
    """Drains a subprocess pipe in a daemon thread while keeping memory bounded."""

    def __init__(self, stream, max_bytes: Optional[int]) -> None:
        self._stream = stream
        self._max_bytes = max_bytes
        self._chunks: collections.deque[bytes] = collections.deque()
        self._total = 0
        self._bytes_seen = 0
        self._last_activity = time.monotonic()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._drain, daemon=True)
        self._thread.start()

    def _drain(self) -> None:
        try:
            while True:
                data = self._stream.read(4096)
                if not data:
                    break
                now = time.monotonic()
                with self._lock:
                    self._last_activity = now
                    self._bytes_seen += len(data)
                    if self._max_bytes is None:
                        self._chunks.append(data)
                        self._total += len(data)
                    else:
                        if len(data) >= self._max_bytes:
                            self._chunks.clear()
                            self._chunks.append(data[-self._max_bytes:])
                            self._total = self._max_bytes
                        else:
                            self._chunks.append(data)
                            self._total += len(data)
                            while self._total > self._max_bytes and self._chunks:
                                dropped = self._chunks.popleft()
                                self._total -= len(dropped)
        except Exception:
            pass
        finally:
            try:
                self._stream.close()
            except Exception:
                pass

    @property
    def last_activity(self) -> float:
        with self._lock:
            return self._last_activity

    def join_and_get(self, timeout: float = 2.0) -> bytes:
        self._thread.join(timeout=timeout)
        with self._lock:
            data = b"".join(self._chunks)
            if self._max_bytes is not None and len(data) > self._max_bytes:
                return data[-self._max_bytes:]
            return data


def _dir_size_signature(directory: Path) -> int:
    total = 0
    try:
        for entry in directory.iterdir():
            try:
                if entry.is_file():
                    total += entry.stat().st_size
            except OSError:
                pass
    except OSError:
        pass
    return total


def _run_subprocess(
    args: Sequence[str],
    *,
    cancel_event: Optional[threading.Event] = None,
    timeout: float = DEFAULT_FFMPEG_TIMEOUT,
    inactivity_timeout: Optional[float] = DEFAULT_INACTIVITY_TIMEOUT,
    capture_stdout: bool = False,
    monitor_dir: Optional[Path] = None,
) -> Tuple[int, bytes, bytes]:
    """Run an external binary with cancellation, timeout, and bounded stderr."""
    if cancel_event is not None and cancel_event.is_set():
        raise ProcessCancelledError("Operation cancelled before starting subprocess.")

    try:
        proc = subprocess.Popen(
            list(args),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture_stdout else subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=_creation_flags(),
        )
    except FileNotFoundError as exc:
        raise FfmpegNotFoundError(
            "FFmpeg/FFprobe could not be launched (file not found). Place ffmpeg/"
            "ffprobe in the 'resources' folder or add them to PATH.\n"
            "اجرای ffmpeg یا ffprobe ممکن نشد. فایل‌ها را در پوشه‌ی resources "
            "قرار دهید یا به PATH سیستم اضافه کنید."
        ) from exc

    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_PROCS.add(proc)

    stdout_reader = _BoundedStreamReader(proc.stdout, max_bytes=2 * 1024 * 1024) if capture_stdout and proc.stdout else None
    stderr_reader = _BoundedStreamReader(proc.stderr, max_bytes=MAX_STDERR_BYTES) if proc.stderr else None

    started = time.monotonic()
    last_activity = started
    last_dir_sig = _dir_size_signature(monitor_dir) if monitor_dir else 0
    last_dir_check = started

    try:
        while proc.poll() is None:
            now = time.monotonic()

            if cancel_event is not None and cancel_event.is_set():
                _terminate_process(proc)
                raise ProcessCancelledError("Media processing was cancelled.")

            if timeout > 0 and (now - started) > timeout:
                _terminate_process(proc)
                raise TimeoutError(
                    f"Media processing timed out after {int(timeout)}s.\n"
                    f"زمان پردازش فایل رسانه‌ای پس از {int(timeout)} ثانیه به پایان رسید."
                )

            if stderr_reader and stderr_reader.last_activity > last_activity:
                last_activity = stderr_reader.last_activity
            if stdout_reader and stdout_reader.last_activity > last_activity:
                last_activity = stdout_reader.last_activity
            if monitor_dir is not None and (now - last_dir_check) >= 0.5:
                last_dir_check = now
                sig = _dir_size_signature(monitor_dir)
                if sig != last_dir_sig:
                    last_dir_sig = sig
                    last_activity = now

            if inactivity_timeout is not None and inactivity_timeout > 0 and (now - last_activity) > inactivity_timeout:
                _terminate_process(proc)
                raise TimeoutError(
                    f"Media processing stalled for more than {int(inactivity_timeout)}s.\n"
                    f"پردازش فایل رسانه‌ای برای بیش از {int(inactivity_timeout)} ثانیه متوقف ماند."
                )

            try:
                proc.wait(timeout=0.02)
                break
            except subprocess.TimeoutExpired:
                pass

        rc = proc.wait()
        stdout_bytes = stdout_reader.join_and_get() if stdout_reader else b""
        stderr_bytes = stderr_reader.join_and_get() if stderr_reader else b""
        return rc, stdout_bytes, stderr_bytes
    finally:
        with _ACTIVE_PROCS_LOCK:
            _ACTIVE_PROCS.discard(proc)


def _parse_optional_float(raw: object) -> Optional[float]:
    if raw is None:
        return None
    if isinstance(raw, str) and raw.strip().upper() in ("", "N/A", "NONE"):
        return None
    try:
        val = float(raw)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return None
    if not math.isfinite(val):
        return float("nan")
    return val


def _parse_optional_int(raw: object) -> Optional[int]:
    if raw is None:
        return None
    try:
        return int(raw)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return None


def probe_media(
    media_path: str | Path,
    *,
    cancel_event: Optional[threading.Event] = None,
    timeout: float = DEFAULT_FFPROBE_TIMEOUT,
) -> MediaInfo:
    """
    Inspect a media file with `ffprobe`, verifying that it is readable and
    contains at least one valid audio stream, and returning authoritative
    timeline metadata.
    """
    path = Path(media_path)
    if not path.exists() or not path.is_file():
        raise MediaValidationError(
            "Selected media file does not exist or cannot be accessed.\n"
            "فایل رسانه‌ای انتخاب‌شده وجود ندارد یا قابل دسترسی نیست."
        )

    ffprobe = _require_ffprobe_bin()
    rc, stdout_bytes, stderr_bytes = _run_subprocess(
        [
            ffprobe,
            "-v", "error",
            "-print_format", "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        cancel_event=cancel_event,
        timeout=timeout,
        inactivity_timeout=timeout,
        capture_stdout=True,
    )
    if rc != 0:
        err = stderr_bytes.decode("utf-8", errors="ignore").strip()[-1000:]
        raise MediaValidationError(
            f"Could not inspect media file (corrupted or unsupported format): {err}\n"
            "بررسی فایل رسانه‌ای ممکن نشد (فایل خراب یا فرمت آن پشتیبانی نمی‌شود)."
        )

    try:
        data = json.loads(stdout_bytes.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        raise MediaValidationError(
            "FFprobe returned unreadable metadata for this media file.\n"
            "خروجی ffprobe برای این فایل قابل خواندن نبود."
        ) from exc

    if not isinstance(data, dict):
        raise MediaValidationError("Unexpected metadata structure from ffprobe.")

    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    if not isinstance(streams, list) or not isinstance(fmt, dict):
        raise MediaValidationError("Malformed stream metadata from ffprobe.")

    audio_streams = [s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"]
    video_streams = [s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"]
    if not audio_streams:
        raise MediaValidationError(
            "This file does not contain an audio track.\n"
            "این فایل هیچ صدای (تراک صوتی) قابل استخراج ندارد."
        )

    audio = audio_streams[0]

    raw_fmt_dur = _parse_optional_float(fmt.get("duration"))
    raw_aud_dur = _parse_optional_float(audio.get("duration"))

    # Explicitly reject invalid duration values (NaN, inf, zero, negative)
    # when present; tolerate genuinely omitted container durations (None)
    # because single-pass segmentation can still decode them authoritatively.
    duration: Optional[float] = None
    for candidate in (raw_aud_dur, raw_fmt_dur):
        if candidate is None:
            continue
        if not math.isfinite(candidate) or candidate <= 0.0:
            raise MediaValidationError(
                "Media file reports an invalid audio duration.\n"
                "مدت زمان فایل صوتی نامعتبر است."
            )
        duration = candidate
        break

    fmt_start = _parse_optional_float(fmt.get("start_time"))
    if fmt_start is None or not math.isfinite(fmt_start):
        fmt_start = 0.0

    aud_start = _parse_optional_float(audio.get("start_time"))
    if aud_start is None or not math.isfinite(aud_start):
        aud_start = fmt_start

    # Playback begins at container `format.start_time` (0s in players).
    # If audio begins strictly after the container/video start (delayed
    # audio track), record the positive relative offset so chunk 0 maps
    # cleanly onto the playback timeline.
    audio_relative_offset = max(0.0, aud_start - fmt_start)

    return MediaInfo(
        has_audio=True,
        duration_seconds=duration,
        format_start_seconds=fmt_start,
        audio_start_seconds=aud_start,
        audio_relative_offset=audio_relative_offset,
        has_video=bool(video_streams),
        audio_codec=str(audio.get("codec_name")) if audio.get("codec_name") else None,
        sample_rate=_parse_optional_int(audio.get("sample_rate")),
        channels=_parse_optional_int(audio.get("channels")),
    )


def _validate_chunk_seconds(chunk_seconds: float) -> float:
    if isinstance(chunk_seconds, bool) or not isinstance(chunk_seconds, (int, float)):
        raise ValueError(f"chunk_seconds must be a finite positive number, got {chunk_seconds!r}")
    val = float(chunk_seconds)
    if not math.isfinite(val) or val < MIN_CHUNK_SECONDS or val > MAX_CHUNK_SECONDS:
        raise ValueError(
            f"chunk_seconds must be between {MIN_CHUNK_SECONDS} and {MAX_CHUNK_SECONDS}, got {chunk_seconds!r}"
        )
    return val


def _probe_chunk_duration(
    chunk_path: Path,
    *,
    cancel_event: Optional[threading.Event] = None,
) -> float:
    info = probe_media(chunk_path, cancel_event=cancel_event)
    if info.duration_seconds is None or info.duration_seconds <= 0.0:
        raise MediaValidationError(f"Could not determine duration of audio chunk '{chunk_path.name}'.")
    return info.duration_seconds


def _parse_segment_manifest(
    manifest_path: Path,
    chunk_dir: Path,
    audio_relative_offset: float,
    *,
    cancel_event: Optional[threading.Event] = None,
) -> List[AudioChunk]:
    """Parse FFmpeg `-segment_list_type csv` into authoritative AudioChunk entries."""
    if not manifest_path.exists():
        raise RuntimeError("FFmpeg did not generate a segment timeline manifest.")

    rows: List[Tuple[Path, Optional[float], Optional[float]]] = []
    with manifest_path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        reader = csv.reader(fh)
        for row in reader:
            if not row:
                continue
            filename = row[0].strip()
            if not filename:
                continue
            chunk_path = Path(filename)
            if not chunk_path.is_absolute():
                chunk_path = chunk_dir / chunk_path.name
            start_val = _parse_optional_float(row[1]) if len(row) > 1 else None
            end_val = _parse_optional_float(row[2]) if len(row) > 2 else None
            if start_val is not None and not math.isfinite(start_val):
                start_val = None
            if end_val is not None and not math.isfinite(end_val):
                end_val = None
            rows.append((chunk_path, start_val, end_val))

    if not rows:
        raise MediaValidationError(
            "No audio segments could be extracted from this media file.\n"
            "هیچ بخش صوتی قابل استخراج از این فایل به دست نیامد."
        )

    chunks: List[AudioChunk] = []
    cursor_ms = int(round(max(0.0, audio_relative_offset) * 1000.0))

    for idx, (chunk_path, raw_start, raw_end) in enumerate(rows):
        if not chunk_path.exists() or chunk_path.stat().st_size == 0:
            raise MediaValidationError(f"Extracted audio chunk '{chunk_path.name}' is empty or missing.")

        if raw_start is not None and raw_end is not None and raw_start >= 0.0 and raw_end > raw_start:
            start_s = raw_start
            end_s = raw_end
            # FFmpeg's segment muxer reports chunk 0's start as 0.0 even when
            # the input audio stream starts later than container/video t=0
            # (e.g., delayed audio track). Align chunk 0's start with the
            # real audio stream offset when CSV end confirms the delay.
            if idx == 0 and audio_relative_offset > 0.05 and start_s < audio_relative_offset < end_s:
                start_s = audio_relative_offset
            start_ms = int(round(start_s * 1000.0))
            end_ms = int(round(end_s * 1000.0))
        else:
            dur = _probe_chunk_duration(chunk_path, cancel_event=cancel_event)
            start_ms = cursor_ms
            end_ms = start_ms + int(round(dur * 1000.0))

        # Prevent negative duration or backwards jump from malformed manifest rows.
        if idx > 0 and start_ms < cursor_ms - 100:
            dur = _probe_chunk_duration(chunk_path, cancel_event=cancel_event)
            start_ms = cursor_ms
            end_ms = start_ms + int(round(dur * 1000.0))

        dur_ms = end_ms - start_ms
        if dur_ms <= 0:
            dur = _probe_chunk_duration(chunk_path, cancel_event=cancel_event)
            dur_ms = max(1, int(round(dur * 1000.0)))
            end_ms = start_ms + dur_ms

        cursor_ms = end_ms
        chunks.append(
            AudioChunk(
                index=idx,
                path=chunk_path,
                start_seconds=start_ms / 1000.0,
                end_seconds=end_ms / 1000.0,
                duration_seconds=dur_ms / 1000.0,
                stream_start_offset=audio_relative_offset if idx == 0 else 0.0,
            )
        )

    # Drop a tiny trailing MP3 encoder-flush padding fragment (<150ms) when
    # multiple chunks exist (typical at exact chunk-boundary durations).
    if len(chunks) > 1 and chunks[-1].duration_seconds < TRAILING_PADDING_THRESHOLD_SECONDS:
        dropped = chunks.pop()
        try:
            dropped.path.unlink(missing_ok=True)
        except OSError:
            pass

    return chunks


def extract_and_split_audio(
    video_path: str | Path,
    out_dir: Path,
    chunk_seconds: float = CHUNK_SECONDS,
    *,
    cancel_event: Optional[threading.Event] = None,
    timeout: float = DEFAULT_FFMPEG_TIMEOUT,
    inactivity_timeout: Optional[float] = DEFAULT_INACTIVITY_TIMEOUT,
    max_chunk_bytes: int = MAX_INLINE_AUDIO_BYTES,
) -> List[AudioChunk]:
    """
    Validate media, extract mono 16kHz 64kbps MP3 audio, and segment it in
    a single FFmpeg pass, returning authoritative `AudioChunk` descriptors
    mapped to the source media playback timeline.
    """
    validated_chunk_s = _validate_chunk_seconds(chunk_seconds)
    if max_chunk_bytes <= 0:
        raise ValueError(f"max_chunk_bytes must be positive, got {max_chunk_bytes!r}")

    info = probe_media(video_path, cancel_event=cancel_event)

    chunk_dir = Path(out_dir) / "chunks"
    chunk_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = chunk_dir / "segments.csv"
    out_pattern = chunk_dir / "chunk_%04d.mp3"

    try:
        rc, _, stderr_bytes = _run_subprocess(
            [
                _ffmpeg_bin(),
                "-y",
                "-nostdin",
                "-v", "error",
                "-i", str(video_path),
                "-map", "0:a:0",
                "-vn",
                "-ac", "1",
                "-ar", "16000",
                "-c:a", "libmp3lame",
                "-b:a", "64k",
                "-f", "segment",
                "-segment_time", str(validated_chunk_s),
                "-segment_list", str(manifest_path),
                "-segment_list_type", "csv",
                "-reset_timestamps", "1",
                str(out_pattern),
            ],
            cancel_event=cancel_event,
            timeout=timeout,
            inactivity_timeout=inactivity_timeout,
            capture_stdout=False,
            monitor_dir=chunk_dir,
        )
        if rc != 0:
            err = stderr_bytes.decode("utf-8", errors="ignore").strip()[-1500:]
            _log.error("ffmpeg segmentation failed (rc=%d).", rc)
            raise RuntimeError(f"ffmpeg failed: {err}")

        chunks = _parse_segment_manifest(
            manifest_path,
            chunk_dir,
            info.audio_relative_offset,
            cancel_event=cancel_event,
        )

        for chunk in chunks:
            size = chunk.path.stat().st_size
            if size > max_chunk_bytes:
                raise MediaValidationError(
                    f"Audio chunk {chunk.index} ({size / (1024 * 1024):.1f} MB) exceeds "
                    f"safe inline upload limit ({max_chunk_bytes / (1024 * 1024):.1f} MB). "
                    "Reduce chunk duration."
                )

        return chunks
    except Exception:
        shutil.rmtree(chunk_dir, ignore_errors=True)
        raise


# ---------------------------------------------------------------------- #
# Legacy helpers retained for compatibility (hardened with validation,
# cancellation, and proper error propagation).
# ---------------------------------------------------------------------- #

def extract_audio(
    video_path: str | Path,
    out_dir: Path,
    *,
    cancel_event: Optional[threading.Event] = None,
    timeout: float = DEFAULT_FFMPEG_TIMEOUT,
) -> Path:
    """Extract mono 16kHz 64kbps MP3 audio from a video file."""
    probe_media(video_path, cancel_event=cancel_event)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "audio.mp3"
    rc, _, stderr_bytes = _run_subprocess(
        [
            _ffmpeg_bin(),
            "-y",
            "-nostdin",
            "-v", "error",
            "-i", str(video_path),
            "-map", "0:a:0",
            "-vn",
            "-ac", "1",
            "-ar", "16000",
            "-c:a", "libmp3lame",
            "-b:a", "64k",
            str(out_path),
        ],
        cancel_event=cancel_event,
        timeout=timeout,
        monitor_dir=out_dir,
    )
    if rc != 0:
        out_path.unlink(missing_ok=True)
        err = stderr_bytes.decode("utf-8", errors="ignore").strip()[-1500:]
        raise RuntimeError(f"ffmpeg failed: {err}")
    return out_path


def get_audio_duration_seconds(
    audio_path: Path,
    *,
    cancel_event: Optional[threading.Event] = None,
) -> float:
    """Return authoritative audio duration in seconds, raising on probe failure."""
    info = probe_media(audio_path, cancel_event=cancel_event)
    if info.duration_seconds is None or info.duration_seconds <= 0.0:
        raise MediaValidationError(
            "Could not determine a valid audio duration for this file.\n"
            "تعیین مدت زمان معتبر برای این فایل صوتی ممکن نشد."
        )
    return info.duration_seconds


def split_audio_fixed_chunks(
    audio_path: Path,
    chunk_seconds: float = CHUNK_SECONDS,
    *,
    cancel_event: Optional[threading.Event] = None,
) -> List[Path]:
    """
    Split an already-extracted audio file into chunks using stream-copy
    segmentation (no re-encoding). Raises on probe failure instead of
    silently treating an unknown-duration file as short.
    """
    validated_chunk_s = _validate_chunk_seconds(chunk_seconds)
    duration = get_audio_duration_seconds(audio_path, cancel_event=cancel_event)
    if duration <= validated_chunk_s:
        if audio_path.stat().st_size > MAX_INLINE_AUDIO_BYTES:
            raise MediaValidationError("Audio file exceeds safe inline payload limit.")
        return [audio_path]

    chunk_dir = audio_path.parent / "chunks"
    chunk_dir.mkdir(exist_ok=True)
    manifest_path = chunk_dir / "segments.csv"
    out_pattern = chunk_dir / f"chunk_%04d{audio_path.suffix or '.mp3'}"

    rc, _, stderr_bytes = _run_subprocess(
        [
            _ffmpeg_bin(),
            "-y",
            "-nostdin",
            "-v", "error",
            "-i", str(audio_path),
            "-c", "copy",
            "-f", "segment",
            "-segment_time", str(validated_chunk_s),
            "-segment_list", str(manifest_path),
            "-segment_list_type", "csv",
            "-reset_timestamps", "1",
            str(out_pattern),
        ],
        cancel_event=cancel_event,
        monitor_dir=chunk_dir,
    )
    if rc != 0:
        shutil.rmtree(chunk_dir, ignore_errors=True)
        err = stderr_bytes.decode("utf-8", errors="ignore").strip()[-1500:]
        raise RuntimeError(f"ffmpeg failed: {err}")

    chunks = _parse_segment_manifest(manifest_path, chunk_dir, 0.0, cancel_event=cancel_event)
    return [c.path for c in chunks]
