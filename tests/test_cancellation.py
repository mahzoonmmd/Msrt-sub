"""Deterministic cancellation tests for video and SRT workers (no arbitrary sleeps)."""
from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import patch

from app.ffmpeg_utils import AudioChunk, ProcessCancelledError
from app.gemini_client import GeminiCancelledError
from app.srt_utils import Segment
from app.workers import SrtTranslateWorker, VideoPipelineWorker


def test_cancel_video_worker_during_audio_extraction_cleans_temp_dir(qtbot):
    entered = threading.Event()
    temp_dirs_seen: list[Path] = []

    def blocking_extract(video_path, out_dir, cancel_event=None, **kwargs):
        temp_dirs_seen.append(Path(out_dir))
        entered.set()
        assert cancel_event is not None
        assert cancel_event.wait(timeout=5.0), "cancel_event was not set"
        raise ProcessCancelledError("cancelled in extract")

    finished_ok = []
    failed = []
    cancelled = []

    with patch("app.workers.extract_and_split_audio", side_effect=blocking_extract):
        worker = VideoPipelineWorker("key", "video.mp4", "en", 6)
        worker.finished_ok.connect(finished_ok.append)
        worker.failed.connect(failed.append)
        worker.cancelled.connect(lambda: cancelled.append(True))

        with qtbot.waitSignal(worker.finished, timeout=5000):
            worker.start()
            assert entered.wait(timeout=3.0)
            worker.cancel()

    assert cancelled == [True]
    assert not finished_ok
    assert not failed
    assert temp_dirs_seen and not temp_dirs_seen[0].exists()


def test_cancel_video_worker_between_chunks_preserves_completed_token_usage(qtbot, tmp_path: Path):
    c0 = tmp_path / "c0.mp3"
    c1 = tmp_path / "c1.mp3"
    c0.write_bytes(b"0")
    c1.write_bytes(b"1")
    chunks = [
        AudioChunk(0, c0, 0.0, 10.0, 10.0),
        AudioChunk(1, c1, 10.0, 20.0, 10.0),
    ]

    chunk0_done = threading.Event()
    proceed_after_cancel = threading.Event()
    tokens_recorded: list[int] = []
    chunks_requested: list[Path] = []

    def fake_transcribe(self, audio_path, src, tgt, time_offset=0.0, chunk_duration=None, media_end=None):
        chunks_requested.append(Path(audio_path))
        if self.on_tokens:
            self.on_tokens(350)
        chunk0_done.set()
        proceed_after_cancel.wait(timeout=5.0)
        return (
            [Segment(time_offset, time_offset + 2.0, "Hello")],
            [Segment(time_offset, time_offset + 2.0, "سلام")],
        )

    finished_ok = []
    cancelled = []

    with patch("app.workers.extract_and_split_audio", return_value=chunks), \
         patch("app.gemini_client.GeminiClient.transcribe_translate_chunk", fake_transcribe):
        worker = VideoPipelineWorker("key", "v.mp4", "en", 6, on_tokens=tokens_recorded.append)
        worker.finished_ok.connect(finished_ok.append)
        worker.cancelled.connect(lambda: cancelled.append(True))

        with qtbot.waitSignal(worker.finished, timeout=5000):
            worker.start()
            assert chunk0_done.wait(timeout=3.0)
            worker.cancel()
            proceed_after_cancel.set()

    assert cancelled == [True]
    assert not finished_ok
    # Only chunk 0 was processed; chunk 1 was never sent after cancel.
    assert chunks_requested == [c0]
    # Tokens consumed by chunk 0 before cancellation MUST still be recorded.
    assert tokens_recorded == [350]


def test_cancel_srt_worker_during_translation(qtbot):
    entered = threading.Event()

    def blocking_translate(self, segs, src, tgt):
        entered.set()
        assert self.cancel_event is not None
        assert self.cancel_event.wait(timeout=5.0)
        raise GeminiCancelledError("cancelled")

    finished_ok = []
    cancelled = []
    failed = []
    srt_text = "1\n00:00:00,000 --> 00:00:02,000\nHello\n"

    with patch("app.gemini_client.GeminiClient.translate_segments", blocking_translate):
        worker = SrtTranslateWorker("key", srt_text=srt_text, source_lang="en", target_lang="fa")
        worker.finished_ok.connect(finished_ok.append)
        worker.cancelled.connect(lambda: cancelled.append(True))
        worker.failed.connect(failed.append)

        with qtbot.waitSignal(worker.finished, timeout=5000):
            worker.start()
            assert entered.wait(timeout=3.0)
            worker.cancel()

    assert cancelled == [True]
    assert not finished_ok
    assert not failed
