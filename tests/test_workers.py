"""Unit tests for VideoPipelineWorker, SrtTranslateWorker, and RechunkWorker."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from app.ffmpeg_utils import AudioChunk
from app.srt_utils import Segment
from app.workers import RechunkWorker, SrtTranslateWorker, VideoPipelineWorker


def test_video_worker_emits_chunk_progress_and_captured_config(tmp_path: Path):
    c0 = tmp_path / "c0.mp3"
    c1 = tmp_path / "c1.mp3"
    c0.write_bytes(b"a")
    c1.write_bytes(b"b")
    chunks = [
        AudioChunk(0, c0, 0.0, 10.0, 10.0),
        AudioChunk(1, c1, 10.0, 18.0, 8.0),
    ]
    progress_details: list[tuple[str, dict]] = []
    results: list[dict] = []
    errors: list[str] = []

    def fake_transcribe(self, audio_path, src, tgt, time_offset=0.0, chunk_duration=None, media_end=None):
        return (
            [Segment(time_offset + 1.0, time_offset + 3.0, "Hello world again")],
            [Segment(time_offset + 1.0, time_offset + 3.0, "سلام دنیا دوباره")],
        )

    with patch("app.workers.extract_and_split_audio", return_value=chunks), \
         patch("app.gemini_client.GeminiClient.transcribe_translate_chunk", fake_transcribe):
        w = VideoPipelineWorker("key", str(tmp_path / "demo.mp4"), "en", 2)
        w.progress_detail.connect(lambda k, p: progress_details.append((k, p)))
        w.finished_ok.connect(results.append)
        w.failed.connect(errors.append)
        w.run()

    assert not errors
    assert len(results) == 1
    res = results[0]
    assert res["job_id"] == w.job_id
    assert res["filename"] == "demo.mp4"
    assert res["source_lang"] == "en"
    assert res["target_lang"] == "fa"
    assert res["words_per_line"] == 2
    assert any(k == "process.step_transcribe_chunk" and p == {"current": 1, "total": 2} for k, p in progress_details)
    assert any(k == "process.step_transcribe_chunk" and p == {"current": 2, "total": 2} for k, p in progress_details)


def test_srt_worker_reads_file_off_gui_and_preserves_timing(tmp_path: Path):
    srt_file = tmp_path / "movie.srt"
    srt_file.write_text(
        "1\n00:00:01,250 --> 00:00:03,750\nHello\nworld\n",
        encoding="utf-8-sig",
    )
    results: list[dict] = []
    legacy: list[str] = []
    errors: list[str] = []

    def fake_translate(self, segs, src, tgt):
        return [Segment(s.start, s.end, "سلام\nدنیا", start_ms=s.start_ms, end_ms=s.end_ms) for s in segs]

    with patch("app.gemini_client.GeminiClient.translate_segments", fake_translate):
        w = SrtTranslateWorker("key", srt_path=str(srt_file), source_lang="en", target_lang="fa")
        w.finished_ok.connect(legacy.append)
        w.finished_result.connect(results.append)
        w.failed.connect(errors.append)
        w.run()

    assert not errors
    assert len(legacy) == 1
    assert len(results) == 1
    assert "00:00:01,250 --> 00:00:03,750" in legacy[0]
    assert "سلام\nدنیا" in legacy[0]
    assert results[0]["filename"] == "movie.srt"
    assert results[0]["target_lang"] == "fa"


def test_srt_worker_reports_invalid_encoding_error(tmp_path: Path):
    bad_file = tmp_path / "binary.srt"
    bad_file.write_bytes(b"\x00\x01\x02\xff\xfe")
    errors: list[str] = []
    w = SrtTranslateWorker("key", srt_path=str(bad_file), source_lang="en", target_lang="fa")
    w.failed.connect(errors.append)
    w.run()
    assert len(errors) == 1
    assert "UTF-8" in errors[0] or "binary" in errors[0].lower()


def test_rechunk_worker_rebuild_detailed_matches_rebuild():
    src = [Segment(0.0, 4.0, "one two three four five six")]
    tr = [Segment(0.0, 4.0, "یک دو سه چهار پنج شش")]
    sf, tf, s_srt, t_srt = RechunkWorker.rebuild_detailed(src, tr, 3)
    s_srt2, t_srt2 = RechunkWorker.rebuild(src, tr, 3)
    assert len(sf) == 2 and len(tf) == 2
    assert s_srt == s_srt2 and t_srt == t_srt2
