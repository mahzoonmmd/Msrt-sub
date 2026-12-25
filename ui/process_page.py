"""
process_page.py
----------------
Main "Process Video" page with an explicit job lifecycle, cooperative
cancellation, stale-signal isolation, O(log n) subtitle playback sync,
and click-to-seek navigation.
"""
from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from app.config import Settings, UsageTracker
from app.history import HistoryStore
from app.i18n import t
from app.srt_utils import Segment, SegmentIndex, strip_timestamps
from app.styles import DARK, LIGHT
from app.workers import JobState, RechunkWorker, VideoPipelineWorker
from ui.icons import icon as get_icon
from ui.video_player import VideoPreviewPlayer
from ui.widgets import BidiTextEdit, Card, DropArea, StyledComboBox, SuccessBanner, leading_alignment


class ProcessPage(QWidget):
    def __init__(
        self,
        settings: Settings,
        usage: UsageTracker,
        history: HistoryStore,
        banner: SuccessBanner,
        on_show_info=None,
        parent=None,
    ):
        super().__init__(parent)
        self.settings = settings
        self.usage = usage
        self.history = history
        self.banner = banner
        self.on_show_info = on_show_info

        self.video_path: Optional[str] = None
        self.worker: Optional[VideoPipelineWorker] = None
        self._retiring_workers: List[VideoPipelineWorker] = []
        self._state: JobState = JobState.IDLE
        self._active_job_id: Optional[str] = None
        self._current_history_id: Optional[str] = None

        self.result: Optional[dict] = None
        self._flowed_src_segments: Optional[List[Segment]] = None
        self._flowed_tr_segments: Optional[List[Segment]] = None
        self._src_index: SegmentIndex = SegmentIndex([])
        self._tr_index: SegmentIndex = SegmentIndex([])

        self._build_ui()
        self.retranslate()

    @property
    def job_state(self) -> JobState:
        return self._state

    def is_busy(self) -> bool:
        return self._state in (JobState.PREPARING, JobState.RUNNING, JobState.CANCELLING)

    # ------------------------------------------------------------------ #
    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        outer.addWidget(scroll)

        container = QWidget()
        scroll.setWidget(container)

        root = QVBoxLayout(container)
        root.setContentsMargins(32, 28, 32, 28)
        root.setSpacing(18)

        title_row = QHBoxLayout()
        self.title = QLabel()
        self.title.setObjectName("PageTitle")
        self.info_btn = QPushButton()
        self.info_btn.setObjectName("IconButton")
        self.info_btn.setFixedSize(28, 28)
        self.info_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.info_btn.clicked.connect(self._show_info)
        title_row.addWidget(self.title)
        title_row.addWidget(self.info_btn)
        title_row.addStretch()
        root.addLayout(title_row)

        # --- Drop area (shown when no video is selected) ---
        self.drop_area = DropArea("", "")
        self.drop_area.clicked.connect(self._browse_file)
        self.drop_area.file_dropped.connect(self._set_video)
        root.addWidget(self.drop_area)

        # --- Selected-video card ---
        self.selected_card = Card()
        selected_layout = QVBoxLayout(self.selected_card)
        selected_layout.setContentsMargins(20, 18, 20, 18)
        selected_layout.setSpacing(14)

        header_row = QHBoxLayout()
        header_row.setSpacing(8)
        self.file_icon_label = QLabel()
        self.file_icon_label.setFixedSize(18, 18)
        self.selected_name_label = QLabel()
        self.selected_name_label.setStyleSheet("font-size: 14px; font-weight: 600;")
        self.selected_name_label.setWordWrap(True)
        self.remove_video_btn = QPushButton()
        self.remove_video_btn.setObjectName("DangerButton")
        self.remove_video_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.remove_video_btn.clicked.connect(self._clear_video)
        header_row.addWidget(self.file_icon_label)
        header_row.addWidget(self.selected_name_label, stretch=1)
        header_row.addWidget(self.remove_video_btn)
        selected_layout.addLayout(header_row)

        split_row = QHBoxLayout()
        split_row.setSpacing(14)

        self.video_player = VideoPreviewPlayer()
        self.video_player.player.positionChanged.connect(self._on_playback_position)
        self.video_player.media_error.connect(self._on_media_error)
        split_row.addWidget(self.video_player, stretch=5)

        self.tabs = QTabWidget()
        self.original_view = BidiTextEdit()
        self.translation_view = BidiTextEdit()
        self.original_view.cue_clicked.connect(lambda idx: self._seek_to_cue("src", idx))
        self.translation_view.cue_clicked.connect(lambda idx: self._seek_to_cue("tr", idx))
        self.tabs.addTab(self.original_view, "")
        self.tabs.addTab(self.translation_view, "")
        self.tabs.hide()
        split_row.addWidget(self.tabs, stretch=6)

        selected_layout.addLayout(split_row)

        self.actions_container = QWidget()
        actions_v = QVBoxLayout(self.actions_container)
        actions_v.setContentsMargins(0, 0, 0, 0)
        actions_v.setSpacing(10)

        wpl_row = QHBoxLayout()
        wpl_row.setSpacing(10)
        self.wpl_label = QLabel()
        self.wpl_spin = QSpinBox()
        self.wpl_spin.setRange(1, 10)
        self.wpl_spin.setValue(self.settings.words_per_line)
        self.wpl_spin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.reapply_btn = QPushButton()
        self.reapply_btn.setObjectName("SecondaryButton")
        self.reapply_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.reapply_btn.clicked.connect(self._reapply_words_per_line)
        wpl_row.addWidget(self.wpl_label)
        wpl_row.addWidget(self.wpl_spin)
        wpl_row.addWidget(self.reapply_btn)
        wpl_row.addStretch()
        actions_v.addLayout(wpl_row)

        export_row = QHBoxLayout()
        export_row.setSpacing(10)
        self.download_en_btn = QPushButton()
        self.download_fa_btn = QPushButton()
        self.copy_btn = QPushButton()
        for b in (self.download_en_btn, self.download_fa_btn, self.copy_btn):
            b.setObjectName("SecondaryButton")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
        self.download_en_btn.clicked.connect(lambda: self._download("en"))
        self.download_fa_btn.clicked.connect(lambda: self._download("fa"))
        self.copy_btn.clicked.connect(self._copy_plain)
        export_row.addWidget(self.download_en_btn)
        export_row.addWidget(self.download_fa_btn)
        export_row.addWidget(self.copy_btn)
        export_row.addStretch()
        actions_v.addLayout(export_row)

        self.actions_container.hide()
        selected_layout.addWidget(self.actions_container)

        self.selected_card.hide()
        root.addWidget(self.selected_card)

        # --- Options: source language + start/cancel ---
        self.options_container = QWidget()
        options_row = QHBoxLayout(self.options_container)
        options_row.setContentsMargins(0, 0, 0, 0)
        options_row.setSpacing(14)

        self.lang_label = QLabel()
        self.lang_combo = StyledComboBox()
        options_row.addWidget(self.lang_label)
        options_row.addWidget(self.lang_combo)
        options_row.addStretch()

        self.start_btn = QPushButton()
        self.start_btn.setObjectName("PrimaryButton")
        self.start_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.start_btn.clicked.connect(self._start_processing)
        options_row.addWidget(self.start_btn)

        self.cancel_btn = QPushButton()
        self.cancel_btn.setObjectName("DangerButton")
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_btn.clicked.connect(self._cancel_processing)
        self.cancel_btn.hide()
        options_row.addWidget(self.cancel_btn)

        root.addWidget(self.options_container)

        # --- Progress ---
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.hide()
        root.addWidget(self.progress_bar)

        self.status_label = QLabel()
        self.status_label.setObjectName("HelperText")
        self.status_label.setWordWrap(True)
        self.status_label.hide()
        root.addWidget(self.status_label)

        root.addStretch()

    # ------------------------------------------------------------------ #
    def retranslate(self) -> None:
        lang = self.settings.language
        lead_align = leading_alignment(lang == "fa")
        self.title.setText(t("nav.process", lang))
        self.drop_area.set_texts(t("process.drop_title", lang), t("process.drop_subtitle", lang))
        self.remove_video_btn.setText(t("process.remove_video", lang))
        self.lang_label.setText(t("process.source_lang", lang))
        cur = self.lang_combo.currentIndex()
        self.lang_combo.clear()
        self.lang_combo.addItem(t("process.lang_en", lang), "en")
        self.lang_combo.addItem(t("process.lang_fa", lang), "fa")
        self.lang_combo.setCurrentIndex(max(cur, 0))
        self.start_btn.setText(t("process.start", lang))
        self.cancel_btn.setText(t("process.cancel", lang))
        self.info_btn.setToolTip(t("process.info_tooltip", lang))
        self.tabs.setTabText(0, t("process.tab_original", lang))
        self.tabs.setTabText(1, t("process.tab_translation", lang))
        self.wpl_label.setText(t("process.words_per_line", lang))
        self.reapply_btn.setText(t("process.reapply", lang))
        self.download_en_btn.setText(t("process.download_en", lang))
        self.download_fa_btn.setText(t("process.download_fa", lang))
        self.copy_btn.setText(t("process.copy_plain", lang))
        for lbl in (
            self.title,
            self.selected_name_label,
            self.lang_label,
            self.wpl_label,
            self.status_label,
        ):
            lbl.setAlignment(lead_align)
        self._apply_icon_colors()
        if self.video_path:
            self.selected_name_label.setText(Path(self.video_path).name)

    def _show_info(self) -> None:
        if self.on_show_info:
            self.on_show_info()

    def _apply_icon_colors(self) -> None:
        c = DARK if self.settings.theme == "dark" else LIGHT
        self.info_btn.setIcon(get_icon("info", color=c["text_secondary"], size=15))
        self.drop_area.set_icon("upload", color=c["text_tertiary"], size=26)
        self.file_icon_label.setPixmap(get_icon("film", color=c["text_secondary"], size=16).pixmap(16, 16))
        self.remove_video_btn.setIcon(get_icon("trash", color=c["danger"], size=13))
        self.reapply_btn.setIcon(get_icon("refresh", color=c["text"], size=13))
        self.download_en_btn.setIcon(get_icon("download", color=c["text"], size=13))
        self.download_fa_btn.setIcon(get_icon("download", color=c["text"], size=13))
        self.copy_btn.setIcon(get_icon("copy", color=c["text"], size=13))
        self.cancel_btn.setIcon(get_icon("close", color=c["danger"], size=12))

    def apply_theme(self) -> None:
        self._apply_icon_colors()

    # ------------------------------------------------------------------ #
    def _set_controls_locked(self, locked: bool) -> None:
        self.start_btn.setEnabled(not locked)
        self.lang_combo.setEnabled(not locked)
        self.remove_video_btn.setEnabled(not locked)
        self.drop_area.setEnabled(not locked)

    def _browse_file(self) -> None:
        if self.is_busy():
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "", "", "Video Files (*.mp4 *.mov *.mkv *.avi *.webm)"
        )
        if path:
            self._set_video(path)

    def _set_video(self, path: str) -> None:
        if self.is_busy():
            return
        if not path.lower().endswith((".mp4", ".mov", ".mkv", ".avi", ".webm")):
            return
        self._clear_status()
        self.video_path = path
        self._current_history_id = None
        self.result = None
        self._flowed_src_segments = None
        self._flowed_tr_segments = None
        self._src_index = SegmentIndex([])
        self._tr_index = SegmentIndex([])
        self.tabs.hide()
        self.actions_container.hide()
        self.selected_name_label.setText(Path(path).name)
        self.drop_area.hide()
        self.selected_card.show()
        self.options_container.show()
        self.video_player.load(path)

    def _clear_video(self) -> None:
        if self.is_busy():
            return
        self._clear_status()
        self.video_path = None
        self._current_history_id = None
        self.video_player.clear()
        self.selected_card.hide()
        self.drop_area.show()
        self.options_container.show()
        self.tabs.hide()
        self.actions_container.hide()
        self.result = None
        self._flowed_src_segments = None
        self._flowed_tr_segments = None
        self._src_index = SegmentIndex([])
        self._tr_index = SegmentIndex([])

    def _clear_status(self) -> None:
        self.status_label.hide()
        self.status_label.setText("")
        self.progress_bar.hide()
        self.cancel_btn.hide()

    def _on_media_error(self, error_string: str) -> None:
        self.status_label.setText(f"{t('process.media_error', self.settings.language)} {error_string}")
        self.status_label.show()

    def _start_processing(self) -> None:
        if self.is_busy():
            return
        lang = self.settings.language
        self._clear_status()
        if not self.settings.api_key:
            self.status_label.setText(t("process.no_api_key", lang))
            self.status_label.show()
            return
        if not self.video_path:
            self.status_label.setText(t("process.no_file", lang))
            self.status_label.show()
            return

        self._state = JobState.PREPARING
        self._set_controls_locked(True)
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.show()
        self.progress_bar.show()
        self.status_label.show()
        self.tabs.hide()
        self.actions_container.hide()

        source_lang = self.lang_combo.currentData()
        worker = VideoPipelineWorker(
            api_key=self.settings.api_key,
            video_path=self.video_path,
            source_lang=source_lang,
            words_per_line=self.wpl_spin.value(),
            on_tokens=self.usage.add,
        )
        job_id = worker.job_id
        self.worker = worker
        self._active_job_id = job_id
        self._state = JobState.RUNNING

        worker.progress_detail.connect(lambda k, p, jid=job_id: self._on_progress_detail(jid, k, p))
        worker.finished_ok.connect(lambda res, jid=job_id: self._on_finished(jid, res))
        worker.failed.connect(lambda msg, jid=job_id: self._on_failed(jid, msg))
        worker.cancelled.connect(lambda jid=job_id: self._on_cancelled(jid))
        worker.finished.connect(lambda w=worker: self._on_worker_thread_finished(w))
        worker.start()

    def _cancel_processing(self) -> None:
        if self._state not in (JobState.PREPARING, JobState.RUNNING):
            return
        self._state = JobState.CANCELLING
        self.cancel_btn.setEnabled(False)
        self.status_label.setText(t("process.cancelling", self.settings.language))
        self.status_label.show()
        if self.worker is not None:
            self.worker.cancel()

    def _on_progress_detail(self, job_id: str, key: str, params: dict) -> None:
        if job_id != self._active_job_id or self._state != JobState.RUNNING:
            return
        template = t(key, self.settings.language)
        try:
            text = template.format(**params) if params else template
        except Exception:
            text = template
        self.status_label.setText(text)
        self.status_label.show()

    def _apply_flowed_display(
        self,
        src_flowed: List[Segment],
        tr_flowed: List[Segment],
        source_lang: str,
        target_lang: str,
    ) -> tuple[str, str]:
        self._flowed_src_segments = src_flowed
        self._flowed_tr_segments = tr_flowed
        self._src_index = SegmentIndex(src_flowed)
        self._tr_index = SegmentIndex(tr_flowed)

        self.original_view.set_segments(src_flowed, source_lang)
        self.translation_view.set_segments(tr_flowed, target_lang)

        original_text = strip_timestamps(src_flowed)
        translated_text = strip_timestamps(tr_flowed)
        return original_text, translated_text

    def _on_finished(self, job_id: str, result: dict) -> None:
        if job_id != self._active_job_id or self._state != JobState.RUNNING:
            return
        self._state = JobState.COMPLETED
        self.result = result
        self._clear_status()
        self._set_controls_locked(False)
        self.options_container.hide()

        src_lang = result["source_lang"]
        tgt_lang = result["target_lang"]
        src_flowed = result.get("flowed_src")
        tr_flowed = result.get("flowed_translated")
        if src_flowed is None or tr_flowed is None:
            src_flowed, tr_flowed, srt_src, srt_tr = RechunkWorker.rebuild_detailed(
                result["segments_src"], result["segments_translated"], result.get("words_per_line", self.wpl_spin.value())
            )
            result["srt_src"] = srt_src
            result["srt_translated"] = srt_tr

        original_text, translated_text = self._apply_flowed_display(
            src_flowed, tr_flowed, src_lang, tgt_lang
        )

        self.tabs.show()
        self.actions_container.show()
        self.banner.show_message(t("process.success", self.settings.language))

        item = self.history.add(
            kind="video",
            filename=result.get("filename") or (Path(self.video_path).name if self.video_path else "video"),
            source_lang=src_lang,
            words_per_line=result.get("words_per_line", self.wpl_spin.value()),
            original_text=original_text,
            translated_text=translated_text,
            srt_source=result["srt_src"],
            srt_translated=result["srt_translated"],
        )
        self._current_history_id = item.id

    def _on_failed(self, job_id: str, message: str) -> None:
        if job_id != self._active_job_id or self._state not in (JobState.RUNNING, JobState.PREPARING):
            return
        self._state = JobState.FAILED
        self.progress_bar.hide()
        self.cancel_btn.hide()
        self._set_controls_locked(False)
        self.status_label.setText(f"{t('process.error', self.settings.language)} {message}")
        self.status_label.show()

    def _on_cancelled(self, job_id: str) -> None:
        if job_id != self._active_job_id:
            return
        self._state = JobState.IDLE
        self.progress_bar.hide()
        self.cancel_btn.hide()
        self._set_controls_locked(False)
        self.status_label.setText(t("process.cancelled", self.settings.language))
        self.status_label.show()

    def _on_worker_thread_finished(self, worker: VideoPipelineWorker) -> None:
        if worker is self.worker:
            self.worker = None
            if self._state == JobState.CANCELLING:
                self._state = JobState.IDLE
                self.progress_bar.hide()
                self.cancel_btn.hide()
                self._set_controls_locked(False)
                self.status_label.setText(t("process.cancelled", self.settings.language))
                self.status_label.show()
        if worker in self._retiring_workers:
            self._retiring_workers.remove(worker)
        worker.deleteLater()

    def _reapply_words_per_line(self) -> None:
        if not self.result:
            self.banner.show_message(t("process.no_result_yet", self.settings.language), 1800)
            return
        wpl = self.wpl_spin.value()
        src_flowed, tr_flowed, srt_src, srt_tr = RechunkWorker.rebuild_detailed(
            self.result["segments_src"], self.result["segments_translated"], wpl
        )
        self.result["srt_src"] = srt_src
        self.result["srt_translated"] = srt_tr
        self.result["words_per_line"] = wpl

        original_text, translated_text = self._apply_flowed_display(
            src_flowed, tr_flowed, self.result["source_lang"], self.result["target_lang"]
        )

        if self._current_history_id:
            self.history.update(
                self._current_history_id,
                words_per_line=wpl,
                original_text=original_text,
                translated_text=translated_text,
                srt_source=srt_src,
                srt_translated=srt_tr,
            )

        self.settings.words_per_line = wpl
        self.settings.save()
        self.banner.show_message(t("process.reapplied", self.settings.language), 1800)

    def _seek_to_cue(self, which: str, index: int) -> None:
        segs = self._flowed_src_segments if which == "src" else self._flowed_tr_segments
        if not segs or index < 0 or index >= len(segs):
            return
        self.video_player.seek_seconds(segs[index].start)

    def _on_playback_position(self, position_ms: int) -> None:
        t_seconds = position_ms / 1000.0
        if len(self._src_index) > 0:
            self.original_view.highlight_index(self._src_index.find_active(t_seconds))
        if len(self._tr_index) > 0:
            self.translation_view.highlight_index(self._tr_index.find_active(t_seconds))

    def _download(self, which: str) -> None:
        if not self.result:
            return
        content = self.result["srt_src"] if which == self.result["source_lang"] else self.result["srt_translated"]
        default_name = f"subtitles_{which}.srt"
        path, _ = QFileDialog.getSaveFileName(self, "", default_name, "SubRip Subtitle (*.srt)")
        if path:
            try:
                Path(path).write_text(content, encoding="utf-8-sig")
            except OSError as exc:
                self.banner.show_message(
                    f"{t('process.save_error', self.settings.language)} {exc}", 3500, kind="error"
                )

    def _copy_plain(self) -> None:
        if not self.result:
            return
        if self.tabs.currentIndex() == 1 and self._flowed_tr_segments:
            text = strip_timestamps(self._flowed_tr_segments)
        elif self._flowed_src_segments:
            text = strip_timestamps(self._flowed_src_segments)
        else:
            text = strip_timestamps(self.result["segments_src"])
        QApplication.clipboard().setText(text)
        self.banner.show_message(t("process.copied", self.settings.language), 1600)

    def shutdown(self, timeout_ms: int = 3000) -> bool:
        """Cooperatively stop running workers and media playback during app exit."""
        self.video_player.clear()
        workers: List[VideoPipelineWorker] = []
        if self.worker is not None:
            workers.append(self.worker)
        workers.extend(self._retiring_workers)

        all_stopped = True
        for w in workers:
            if w.isRunning():
                w.cancel()
                if not w.wait(timeout_ms):
                    all_stopped = False
        return all_stopped
