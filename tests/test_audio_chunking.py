"""Regression and integration tests for audio chunking and media timeline alignment (F-001)."""
from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from app.ffmpeg_utils import AudioChunk, MediaInfo, extract_and_split_audio
from app.workers import VideoPipelineWorker


def _run_worker_with_chunks(chunks: list[AudioChunk], chunk_responses: dict[int, list[dict]]):
    """Run VideoPipelineWorker synchronously against synthetic AudioChunk metadata and mocked Gemini JSON."""
    recorded_calls: list[dict] = []
    results: list[dict] = []
    errors: list[str] = []

    def fake_generate(self, body, retryable_on_parse_failure=False):
        idx = len(recorded_calls)
        recorded_calls.append({"chunk_index": idx})
        return chunk_responses.get(idx, [])

    with patch("app.workers.extract_and_split_audio", return_value=chunks), \
         patch("app.gemini_client.GeminiClient._generate", fake_generate):
        worker = VideoPipelineWorker("fake-key", "input.mp4", "en", 6)
        worker.finished_ok.connect(results.append)
        worker.failed.connect(errors.append)
        worker.run()

    return results, errors, recorded_calls


def test_silence_at_end_of_chunk_does_not_drift_next_chunk(tmp_path: Path):
    """P0 regression test (F-001): speech ends at 540s of a 600s chunk; chunk 1 must start at 600s, not 540s."""
    c0 = tmp_path / "c0.mp3"
    c1 = tmp_path / "c1.mp3"
    c0.write_bytes(b"fake0")
    c1.write_bytes(b"fake1")

    chunks = [
        AudioChunk(index=0, path=c0, start_seconds=0.0, end_seconds=600.0, duration_seconds=600.0),
        AudioChunk(index=1, path=c1, start_seconds=600.0, end_seconds=1200.0, duration_seconds=600.0),
    ]
    responses = {
        0: [{"start": 5.0, "end": 540.0, "original": "First chunk ends early", "translated": "بخش اول زود تمام می‌شود"}],
        1: [{"start": 10.0, "end": 20.0, "original": "Second chunk line", "translated": "خط بخش دوم"}],
    }
    results, errors, _ = _run_worker_with_chunks(chunks, responses)
    assert not errors
    assert len(results) == 1
    segs = results[0]["segments_src"]
    tr_segs = results[0]["segments_translated"]
    assert len(segs) == 2
    assert segs[0].start == pytest.approx(5.0)
    assert segs[0].end == pytest.approx(540.0)
    # Chunk 1 cue at 10..20s relative MUST map to 610..620s, NEVER 550..560s.
    assert segs[1].start == pytest.approx(610.0)
    assert segs[1].end == pytest.approx(620.0)
    # Source and translated timelines must stay strictly identical.
    assert [(s.start, s.end) for s in segs] == [(s.start, s.end) for s in tr_segs]


def test_completely_silent_middle_chunk_preserves_third_chunk_timeline(tmp_path: Path):
    paths = [tmp_path / f"c{i}.mp3" for i in range(3)]
    for p in paths:
        p.write_bytes(b"fake")

    chunks = [
        AudioChunk(index=0, path=paths[0], start_seconds=0.0, end_seconds=599.976, duration_seconds=599.976),
        AudioChunk(index=1, path=paths[1], start_seconds=599.976, end_seconds=1199.988, duration_seconds=600.012),
        AudioChunk(index=2, path=paths[2], start_seconds=1199.988, end_seconds=1450.250, duration_seconds=250.262),
    ]
    responses = {
        0: [{"start": 1.0, "end": 4.0, "original": "Intro", "translated": "مقدمه"}],
        1: [],  # Completely silent middle chunk!
        2: [{"start": 12.5, "end": 18.0, "original": "After silence", "translated": "بعد از سکوت"}],
    }
    results, errors, _ = _run_worker_with_chunks(chunks, responses)
    assert not errors
    segs = results[0]["segments_src"]
    assert len(segs) == 2
    assert segs[1].start == pytest.approx(1199.988 + 12.5, abs=0.002)
    assert segs[1].end == pytest.approx(1199.988 + 18.0, abs=0.002)


def test_speech_beginning_late_and_final_partial_chunk(tmp_path: Path):
    paths = [tmp_path / f"c{i}.mp3" for i in range(4)]
    for p in paths:
        p.write_bytes(b"fake")

    chunks = [
        AudioChunk(index=0, path=paths[0], start_seconds=0.0, end_seconds=300.024, duration_seconds=300.024),
        AudioChunk(index=1, path=paths[1], start_seconds=300.024, end_seconds=600.012, duration_seconds=299.988),
        AudioChunk(index=2, path=paths[2], start_seconds=600.012, end_seconds=900.036, duration_seconds=300.024),
        AudioChunk(index=3, path=paths[3], start_seconds=900.036, end_seconds=942.500, duration_seconds=42.464),
    ]
    responses = {
        0: [{"start": 250.0, "end": 255.0, "original": "Late start", "translated": "شروع دیر"}],
        1: [{"start": 120.0, "end": 125.0, "original": "Mid chunk", "translated": "میانه"}],
        2: [{"start": 0.5, "end": 3.5, "original": "Third chunk", "translated": "سوم"}],
        3: [{"start": 35.0, "end": 42.0, "original": "Final partial", "translated": "بخش آخر"}],
    }
    results, errors, _ = _run_worker_with_chunks(chunks, responses)
    assert not errors
    segs = results[0]["segments_src"]
    assert [round(s.start, 3) for s in segs] == [250.0, 420.024, 600.512, 935.036]
    assert [round(s.end, 3) for s in segs] == [255.0, 425.024, 603.512, 942.036]
    # No cue exceeds valid media range.
    for s in segs:
        assert 0.0 <= s.start < s.end <= 942.5 + 0.5


def test_offset_applied_exactly_once_for_non_zero_stream_start(tmp_path: Path):
    c0 = tmp_path / "c0.mp3"
    c0.write_bytes(b"fake")
    chunks = [
        AudioChunk(
            index=0, path=c0, start_seconds=3.0, end_seconds=13.0,
            duration_seconds=10.0, stream_start_offset=3.0,
        )
    ]
    responses = {
        0: [{"start": 1.5, "end": 4.5, "original": "Delayed audio", "translated": "صدای با تاخیر"}],
    }
    results, errors, _ = _run_worker_with_chunks(chunks, responses)
    assert not errors
    seg = results[0]["segments_src"][0]
    assert seg.start == pytest.approx(4.5)
    assert seg.end == pytest.approx(7.5)


@pytest.mark.integration
def test_single_short_video_integration(synthetic_media_factory, tmp_path: Path):
    video = synthetic_media_factory(name="short.mp4", duration=4.0)
    chunks = extract_and_split_audio(video, tmp_path / "out", chunk_seconds=30.0)
    assert len(chunks) == 1
    assert chunks[0].index == 0
    assert chunks[0].start_seconds == pytest.approx(0.0, abs=0.05)
    assert chunks[0].end_seconds == pytest.approx(4.0, abs=0.2)
    assert chunks[0].duration_seconds == pytest.approx(4.0, abs=0.2)
    assert chunks[0].path.exists() and chunks[0].path.stat().st_size > 0


@pytest.mark.integration
def test_multiple_chunks_and_partial_final_chunk_integration(synthetic_media_factory, tmp_path: Path):
    video = synthetic_media_factory(name="multi.mp4", duration=11.0)
    chunks = extract_and_split_audio(video, tmp_path / "out", chunk_seconds=4.0)
    assert len(chunks) == 3
    # Contiguous, non-overlapping, authoritative timeline without cumulative drift.
    assert chunks[0].start_seconds == pytest.approx(0.0, abs=0.05)
    for prev, nxt in zip(chunks, chunks[1:], strict=False):
        assert nxt.start_seconds == pytest.approx(prev.end_seconds, abs=0.002)
        assert nxt.duration_seconds > 0.0
    assert chunks[-1].end_seconds == pytest.approx(11.0, abs=0.25)
    assert chunks[-1].duration_seconds < 4.0


@pytest.mark.integration
def test_exact_chunk_boundary_duration_avoids_tiny_padding_chunk(synthetic_media_factory, tmp_path: Path):
    video = synthetic_media_factory(name="exact.mp4", duration=10.0)
    chunks = extract_and_split_audio(video, tmp_path / "out", chunk_seconds=5.0)
    assert len(chunks) == 2
    assert chunks[0].duration_seconds == pytest.approx(5.0, abs=0.15)
    assert chunks[1].duration_seconds == pytest.approx(5.0, abs=0.15)
    assert chunks[-1].end_seconds == pytest.approx(10.0, abs=0.2)


@pytest.mark.integration
def test_silent_video_produces_valid_chunks(synthetic_media_factory, tmp_path: Path):
    video = synthetic_media_factory(name="silent.mp4", duration=7.0, silent=True)
    chunks = extract_and_split_audio(video, tmp_path / "out", chunk_seconds=3.0)
    assert len(chunks) >= 2
    assert chunks[-1].end_seconds == pytest.approx(7.0, abs=0.25)


@pytest.mark.integration
def test_delayed_audio_stream_start_offset_integration(tmp_path: Path):
    """Video starts at 0s while audio track starts at +3s: chunk 0 must begin near 3s, not 0s."""
    video = tmp_path / "delayed.mp4"
    proc = subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "color=c=black:s=64x64:r=2:d=10",
            "-itsoffset", "3", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=7",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac",
            str(video),
        ],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="ignore")

    chunks = extract_and_split_audio(video, tmp_path / "out", chunk_seconds=4.0)
    assert len(chunks) >= 2
    assert chunks[0].start_seconds == pytest.approx(3.0, abs=0.15)
    assert chunks[0].stream_start_offset == pytest.approx(3.0, abs=0.15)
    assert chunks[-1].end_seconds == pytest.approx(10.0, abs=0.25)
    # Chunk 1 must start seamlessly where chunk 0 ended.
    assert chunks[1].start_seconds == pytest.approx(chunks[0].end_seconds, abs=0.002)


@pytest.mark.integration
def test_container_missing_duration_metadata_still_segments_accurately(synthetic_media_factory, tmp_path: Path):
    """Even when ffprobe omits duration (duration_seconds=None), single-pass segmenter still produces exact timeline."""
    video = synthetic_media_factory(name="nodur.mp4", duration=8.0)
    nodur_info = MediaInfo(
        has_audio=True,
        duration_seconds=None,
        format_start_seconds=0.0,
        audio_start_seconds=0.0,
        audio_relative_offset=0.0,
        has_video=True,
    )
    with patch("app.ffmpeg_utils.probe_media", return_value=nodur_info):
        chunks = extract_and_split_audio(video, tmp_path / "out", chunk_seconds=3.0)
    assert len(chunks) == 3
    assert chunks[-1].end_seconds == pytest.approx(8.0, abs=0.25)


@pytest.mark.integration
def test_end_to_end_pipeline_real_ffmpeg_mocked_gemini(synthetic_media_factory, tmp_path: Path):
    """Full integration: real FFmpeg synthetic multi-chunk video + mocked Gemini JSON -> aligned SRT."""
    video = synthetic_media_factory(name="e2e.mp4", duration=9.0)

    def fake_generate(self, body, retryable_on_parse_failure=False):
        return [
            {"start": 0.2, "end": 0.8, "original": "Hello world", "translated": "سلام دنیا"},
        ]

    results = []
    errors = []
    with patch("app.workers.extract_and_split_audio", wraps=lambda vp, td, **kw: extract_and_split_audio(vp, td, chunk_seconds=4.0, **kw)), \
         patch("app.gemini_client.GeminiClient._generate", fake_generate):
        w = VideoPipelineWorker("test-key", str(video), "en", 6)
        w.finished_ok.connect(results.append)
        w.failed.connect(errors.append)
        w.run()

    assert not errors
    assert len(results) == 1
    segs = results[0]["segments_src"]
    assert len(segs) == 3
    assert segs[0].start == pytest.approx(0.2, abs=0.05)
    assert segs[1].start == pytest.approx(4.2, abs=0.15)
    assert segs[2].start == pytest.approx(8.2, abs=0.15)
