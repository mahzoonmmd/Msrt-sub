"""GUI lifecycle, state-machine, stale-signal, click-to-seek, security, and shutdown tests."""
from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from app.config import Settings, UsageTracker
from app.ffmpeg_utils import AudioChunk, ProcessCancelledError
from app.gemini_client import GeminiCancelledError
from app.history import HistoryStore
from app.srt_utils import Segment
from app.workers import JobState
from ui.main_window import MainWindow
from ui.process_page import ProcessPage
from ui.srt_page import SrtPage
from ui.widgets import BidiTextEdit, ElidedLabel, SuccessBanner, bidi_html, leading_alignment


@pytest.mark.gui
def test_process_page_locks_controls_and_distinguishes_cancelling_from_cancelled(
    qtbot, isolated_app_dir: Path, tmp_path: Path
):
    settings = Settings(api_key="test-key", language="en", onboarding_done=True)
    usage = UsageTracker()
    history = HistoryStore()
    banner = SuccessBanner()
    page = ProcessPage(settings, usage, history, banner)
    qtbot.addWidget(page)

    video = tmp_path / "clip.mp4"
    video.write_bytes(b"fake")
    page._set_video(str(video))

    entered = threading.Event()
    release_cancel = threading.Event()

    def slow_extract(video_path, out_dir, cancel_event=None, **kwargs):
        entered.set()
        assert cancel_event is not None
        cancel_event.wait(timeout=5.0)
        release_cancel.wait(timeout=5.0)
        raise ProcessCancelledError("cancelled")

    with patch("app.workers.extract_and_split_audio", side_effect=slow_extract):
        page._start_processing()
        assert entered.wait(timeout=3.0)
        assert page.job_state == JobState.RUNNING
        assert not page.start_btn.isEnabled()
        assert not page.remove_video_btn.isEnabled()
        assert not page.lang_combo.isEnabled()

        # Attempting to remove or replace video while running must be ignored.
        page._clear_video()
        assert page.video_path == str(video)

        # Request cancellation -> enters CANCELLING, start stays disabled until thread exits!
        page._cancel_processing()
        assert page.job_state == JobState.CANCELLING
        assert not page.cancel_btn.isEnabled()
        assert not page.start_btn.isEnabled()

        worker = page.worker
        assert worker is not None
        with qtbot.waitSignal(worker.finished, timeout=5000):
            release_cancel.set()

        qtbot.waitUntil(lambda: page.job_state == JobState.IDLE, timeout=3000)
        assert page.start_btn.isEnabled()
        assert page.remove_video_btn.isEnabled()
        # Cancelled job must NOT save to history.
        assert history.all() == []


@pytest.mark.gui
def test_process_page_ignores_stale_signals_and_updates_history_on_reapply(
    qtbot, isolated_app_dir: Path, tmp_path: Path
):
    settings = Settings(api_key="test-key", language="en", words_per_line=6, onboarding_done=True)
    usage = UsageTracker()
    history = HistoryStore()
    banner = SuccessBanner()
    page = ProcessPage(settings, usage, history, banner)
    qtbot.addWidget(page)

    c0 = tmp_path / "c0.mp3"
    c0.write_bytes(b"a")
    video = tmp_path / "demo.mp4"
    video.write_bytes(b"v")
    page._set_video(str(video))

    def fake_transcribe(self, audio_path, src, tgt, time_offset=0.0, chunk_duration=None, media_end=None):
        return (
            [Segment(0.0, 4.0, "one two three four five six"), Segment(5.0, 9.0, "seven eight nine ten")],
            [Segment(0.0, 4.0, "یک دو سه چهار پنج شش"), Segment(5.0, 9.0, "هفت هشت نه ده")],
        )

    with patch("app.workers.extract_and_split_audio", return_value=[AudioChunk(0, c0, 0.0, 10.0, 10.0)]), \
         patch("app.gemini_client.GeminiClient.transcribe_translate_chunk", fake_transcribe):
        page._start_processing()
        qtbot.waitUntil(lambda: page.job_state == JobState.COMPLETED and page.worker is None, timeout=5000)

    assert len(history.all()) == 1

    # Inject a stale signal with a wrong job_id -> must NOT overwrite result or add history.
    page._on_finished("stale-old-job-id", {"source_lang": "fa", "target_lang": "en", "segments_src": []})
    assert page.result["source_lang"] == "en"
    assert len(history.all()) == 1

    # Click-to-seek on cue 1 must seek video player to 5000 ms.
    seek_targets: list[float] = []
    with patch.object(page.video_player, "seek_seconds", side_effect=seek_targets.append):
        page.original_view.cue_clicked.emit(1)
    assert seek_targets == [5.0]

    # Reapply with words_per_line = 3 -> updates display, result, AND saved history!
    page.wpl_spin.setValue(3)
    page._reapply_words_per_line()
    updated = history.all()[0]
    assert updated.words_per_line == 3
    assert updated.srt_source == page.result["srt_src"]


@pytest.mark.gui
def test_srt_page_captures_direction_at_startup_supports_cancel_and_saves_history(
    qtbot, isolated_app_dir: Path, tmp_path: Path
):
    settings = Settings(api_key="test-key", language="en", onboarding_done=True)
    usage = UsageTracker()
    banner = SuccessBanner()
    history = HistoryStore()
    page = SrtPage(settings, usage, banner, history=history)
    qtbot.addWidget(page)

    srt_file = tmp_path / "sample.srt"
    srt_file.write_text("1\n00:00:01,000 --> 00:00:03,000\nHello world\n", encoding="utf-8")
    page._set_srt(str(srt_file))
    # Select EN -> FA (index 0)
    page.dir_combo.setCurrentIndex(0)

    started_evt = threading.Event()
    release_evt = threading.Event()

    def slow_translate(self, segs, src, tgt):
        started_evt.set()
        release_evt.wait(timeout=5.0)
        return [Segment(s.start, s.end, "سلام دنیا", start_ms=s.start_ms, end_ms=s.end_ms) for s in segs]

    with patch("app.gemini_client.GeminiClient.translate_segments", slow_translate):
        page._start()
        assert started_evt.wait(timeout=3.0)
        # Even if dir_combo is changed programmatically mid-flight, completed job MUST use startup ("fa").
        page.dir_combo.setCurrentIndex(1)
        worker = page.worker
        assert worker is not None
        with qtbot.waitSignal(worker.finished, timeout=5000):
            release_evt.set()

    qtbot.waitUntil(lambda: page.job_state == JobState.COMPLETED, timeout=3000)
    assert page.translated_target_lang == "fa"
    items = history.all()
    assert len(items) == 1
    assert items[0].kind == "srt"
    assert items[0].source_lang == "en"


@pytest.mark.gui
def test_srt_page_cancel_does_not_save_history(qtbot, isolated_app_dir: Path, tmp_path: Path):
    settings = Settings(api_key="test-key", language="en", onboarding_done=True)
    usage = UsageTracker()
    banner = SuccessBanner()
    history = HistoryStore()
    page = SrtPage(settings, usage, banner, history=history)
    qtbot.addWidget(page)

    srt_file = tmp_path / "sample.srt"
    srt_file.write_text("1\n00:00:01,000 --> 00:00:03,000\nHello world\n", encoding="utf-8")
    page._set_srt(str(srt_file))

    started_evt = threading.Event()
    release_evt = threading.Event()

    def cancellable_translate(self, segs, src, tgt):
        started_evt.set()
        assert self.cancel_event is not None
        self.cancel_event.wait(timeout=5.0)
        release_evt.wait(timeout=5.0)
        raise GeminiCancelledError("cancelled")

    with patch("app.gemini_client.GeminiClient.translate_segments", cancellable_translate):
        page._start()
        assert started_evt.wait(timeout=3.0)
        worker = page.worker
        assert worker is not None
        page._cancel()
        assert page.job_state == JobState.CANCELLING
        with qtbot.waitSignal(worker.finished, timeout=5000):
            release_evt.set()

    qtbot.waitUntil(lambda: page.job_state == JobState.IDLE and page.worker is None, timeout=3000)
    assert history.all() == []


@pytest.mark.gui
def test_bidi_text_edit_escapes_html_and_blocks_external_resources(qtbot):
    edit = BidiTextEdit()
    qtbot.addWidget(edit)
    malicious = Segment(0.0, 2.0, '<img src="https://evil.example/track.png"><script>alert(1)</script>')
    edit.set_segments([malicious], "en")
    assert "<script>" in edit.toPlainText()
    assert edit.loadResource(2, "https://evil.example/track.png") is None


@pytest.mark.gui
def test_success_banner_cancels_previous_timers(qtbot):
    banner = SuccessBanner()
    qtbot.addWidget(banner)
    banner.show_message("First", duration_ms=50)
    banner.show_message("Second", duration_ms=5000)
    assert banner.text() == "Second"
    assert banner._display_timer.isActive()


@pytest.mark.gui
def test_bidi_text_edit_rtl_alignment_and_srt_metadata(qtbot):
    edit = BidiTextEdit()
    qtbot.addWidget(edit)

    edit.set_segments([Segment(0.0, 2.0, "سلام دنیا")], "fa")
    assert edit.layoutDirection() == Qt.LayoutDirection.RightToLeft
    opt = edit.document().defaultTextOption()
    assert opt.textDirection() == Qt.LayoutDirection.RightToLeft
    assert bool(opt.alignment() & Qt.AlignmentFlag.AlignRight)
    assert bool(opt.alignment() & Qt.AlignmentFlag.AlignAbsolute)

    edit.set_segments([Segment(0.0, 2.0, "Hello world")], "en")
    assert edit.layoutDirection() == Qt.LayoutDirection.LeftToRight
    opt_en = edit.document().defaultTextOption()
    assert opt_en.textDirection() == Qt.LayoutDirection.LeftToRight
    assert bool(opt_en.alignment() & Qt.AlignmentFlag.AlignLeft)

    srt_html = bidi_html("1\n00:00:00,000 --> 00:00:02,000\nسلام دنیا\n", "fa")
    assert 'align="right" dir="ltr">00:00:00,000 --&gt; 00:00:02,000</p>' in srt_html
    assert 'align="right" dir="rtl">سلام دنیا</p>' in srt_html


@pytest.mark.gui
def test_main_window_rtl_and_ltr_switching(qtbot, isolated_app_dir: Path):
    win = MainWindow(enable_onboarding=False)
    qtbot.addWidget(win)

    win.history.add(
        kind="video",
        filename="very_long_english_video_filename_without_spaces_2026_final.mp4",
        source_lang="en",
        words_per_line=6,
        original_text="Hello world",
        translated_text="سلام دنیا",
        srt_source="1\n00:00:00,000 --> 00:00:02,000\nHello world\n",
        srt_translated="1\n00:00:00,000 --> 00:00:02,000\nسلام دنیا\n",
    )

    # Switch to Persian RTL
    win._on_language_change("fa")
    assert win.layoutDirection() == Qt.LayoutDirection.RightToLeft
    assert QApplication.instance().layoutDirection() == Qt.LayoutDirection.RightToLeft
    assert win.settings_page.title.alignment() == leading_alignment(True)
    assert "توکن (محلی)" in win.settings_page.usage_detail.text()
    assert win.about_page._tech_key_labels[0][1].text() == "موتور هوش مصنوعی"
    assert win.about_page._tech_value_labels[0].layoutDirection() == Qt.LayoutDirection.LeftToRight

    win.history_page.refresh(force=True)
    elided_labels = win.history_page.list_container.findChildren(ElidedLabel)
    assert len(elided_labels) == 1
    assert elided_labels[0].alignment() == leading_alignment(True)

    # Switch back to English LTR
    win._on_language_change("en")
    assert win.layoutDirection() == Qt.LayoutDirection.LeftToRight
    assert QApplication.instance().layoutDirection() == Qt.LayoutDirection.LeftToRight
    assert win.settings_page.title.alignment() == leading_alignment(False)
    assert "tokens (local)" in win.settings_page.usage_detail.text()
    assert win.about_page._tech_key_labels[0][1].text() == "AI Engine"

    win.close()


@pytest.mark.gui
def test_main_window_close_event_stops_active_workers_cleanly(qtbot, isolated_app_dir: Path, tmp_path: Path):
    win = MainWindow()
    win.settings.onboarding_done = True
    win.settings.api_key = "test-key"
    qtbot.addWidget(win)

    video = tmp_path / "v.mp4"
    video.write_bytes(b"v")
    win.process_page._set_video(str(video))

    started = threading.Event()

    def wait_cancel(video_path, out_dir, cancel_event=None, **kwargs):
        started.set()
        assert cancel_event is not None
        cancel_event.wait(timeout=5.0)
        raise ProcessCancelledError("shutdown")

    with patch("app.workers.extract_and_split_audio", side_effect=wait_cancel):
        win.process_page._start_processing()
        assert started.wait(timeout=3.0)
        win.close()

    assert win.process_page.worker is None or not win.process_page.worker.isRunning()
