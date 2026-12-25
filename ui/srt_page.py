"""
srt_page.py
-----------
Standalone SRT -> SRT translation with off-GUI file decoding/parsing,
cooperative cancellation, startup-captured direction configuration, and
history persistence.
"""
from __future__ import annotations

from pathlib import Path
from typing import List, Optional

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.config import Settings, UsageTracker
from app.history import HistoryStore
from app.i18n import t
from app.styles import DARK, LIGHT
from app.workers import JobState, SrtTranslateWorker
from ui.icons import icon as get_icon
from ui.widgets import BidiTextEdit, Card, DropArea, StyledComboBox, SuccessBanner, leading_alignment


class SrtPage(QWidget):
    def __init__(
        self,
        settings: Settings,
        usage: UsageTracker,
        banner: SuccessBanner,
        history: Optional[HistoryStore] = None,
        parent=None,
    ):
        super().__init__(parent)
        self.settings = settings
        self.usage = usage
        self.banner = banner
        self.history = history

        self.srt_path: Optional[str] = None
        self.worker: Optional[SrtTranslateWorker] = None
        self._retiring_workers: List[SrtTranslateWorker] = []
        self._state: JobState = JobState.IDLE
        self._active_job_id: Optional[str] = None
        self.translated_srt: Optional[str] = None
        self.translated_target_lang: Optional[str] = None

        self._build_ui()
        self.retranslate()

    @property
    def job_state(self) -> JobState:
        return self._state

    def is_busy(self) -> bool:
        return self._state in (JobState.PREPARING, JobState.RUNNING, JobState.CANCELLING)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(32, 28, 32, 28)
        root.setSpacing(18)

        self.title = QLabel()
        self.title.setObjectName("PageTitle")
        root.addWidget(self.title)

        # --- Drop area ---
        self.drop_area = DropArea("", "")
        self.drop_area.clicked.connect(self._browse_file)
        self.drop_area.file_dropped.connect(self._set_srt)
        root.addWidget(self.drop_area)

        # --- Selected-file row ---
        self.selected_card = Card()
        selected_layout = QHBoxLayout(self.selected_card)
        selected_layout.setContentsMargins(16, 14, 16, 14)
        selected_layout.setSpacing(10)

        self.file_icon_label = QLabel()
        self.file_icon_label.setFixedSize(18, 18)
        self.selected_name_label = QLabel()
        self.selected_name_label.setStyleSheet("font-size: 14px; font-weight: 600;")
        self.selected_name_label.setWordWrap(True)

        self.remove_srt_btn = QPushButton()
        self.remove_srt_btn.setObjectName("DangerButton")
        self.remove_srt_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.remove_srt_btn.clicked.connect(self._clear_srt)

        selected_layout.addWidget(self.file_icon_label)
        selected_layout.addWidget(self.selected_name_label, stretch=1)
        selected_layout.addWidget(self.remove_srt_btn)

        self.selected_card.hide()
        root.addWidget(self.selected_card)

        # --- Direction + start / cancel ---
        options_row = QHBoxLayout()
        options_row.setSpacing(14)
        self.dir_label = QLabel()
        self.dir_label.setObjectName("FieldLabel")
        self.dir_combo = StyledComboBox()
        options_row.addWidget(self.dir_label)
        options_row.addWidget(self.dir_combo)
        options_row.addStretch()

        self.start_btn = QPushButton()
        self.start_btn.setObjectName("PrimaryButton")
        self.start_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.start_btn.clicked.connect(self._start)
        options_row.addWidget(self.start_btn)

        self.cancel_btn = QPushButton()
        self.cancel_btn.setObjectName("DangerButton")
        self.cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel_btn.clicked.connect(self._cancel)
        self.cancel_btn.hide()
        options_row.addWidget(self.cancel_btn)
        root.addLayout(options_row)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.hide()
        root.addWidget(self.progress_bar)

        self.status_label = QLabel()
        self.status_label.setObjectName("HelperText")
        self.status_label.setWordWrap(True)
        self.status_label.hide()
        root.addWidget(self.status_label)

        # --- Result ---
        self.result_card = Card()
        result_layout = QVBoxLayout(self.result_card)
        result_layout.setContentsMargins(4, 4, 4, 4)
        result_layout.setSpacing(10)
        self.result_view = BidiTextEdit()
        result_layout.addWidget(self.result_view)
        self.download_btn = QPushButton()
        self.download_btn.setObjectName("SecondaryButton")
        self.download_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.download_btn.clicked.connect(self._download)
        dl_row = QHBoxLayout()
        dl_row.setContentsMargins(12, 0, 12, 10)
        dl_row.addWidget(self.download_btn)
        dl_row.addStretch()
        result_layout.addLayout(dl_row)
        self.result_card.hide()
        root.addWidget(self.result_card, stretch=1)
        root.addStretch(0)

    def retranslate(self) -> None:
        lang = self.settings.language
        lead_align = leading_alignment(lang == "fa")
        self.title.setText(t("srt.title", lang))
        self.drop_area.set_texts(t("srt.drop_title", lang), t("srt.drop_subtitle", lang))
        self.remove_srt_btn.setText(t("srt.remove_file", lang))
        self.dir_label.setText(t("srt.direction", lang))
        cur = self.dir_combo.currentIndex()
        self.dir_combo.clear()
        self.dir_combo.addItem(t("srt.dir_en_fa", lang), ("en", "fa"))
        self.dir_combo.addItem(t("srt.dir_fa_en", lang), ("fa", "en"))
        self.dir_combo.setCurrentIndex(max(cur, 0))
        self.start_btn.setText(t("srt.start", lang))
        self.cancel_btn.setText(t("srt.cancel", lang))
        self.download_btn.setText(t("srt.download", lang))
        for lbl in (self.title, self.selected_name_label, self.dir_label, self.status_label):
            lbl.setAlignment(lead_align)
        self._apply_icon_colors()
        if self.srt_path:
            self.selected_name_label.setText(Path(self.srt_path).name)

    def _apply_icon_colors(self) -> None:
        c = DARK if self.settings.theme == "dark" else LIGHT
        self.drop_area.set_icon("file-text", color=c["text_tertiary"], size=26)
        self.file_icon_label.setPixmap(get_icon("file-text", color=c["text_secondary"], size=16).pixmap(16, 16))
        self.remove_srt_btn.setIcon(get_icon("trash", color=c["danger"], size=13))
        self.download_btn.setIcon(get_icon("download", color=c["text"], size=13))
        self.cancel_btn.setIcon(get_icon("close", color=c["danger"], size=12))

    def apply_theme(self) -> None:
        self._apply_icon_colors()

    def _set_controls_locked(self, locked: bool) -> None:
        self.start_btn.setEnabled(not locked)
        self.dir_combo.setEnabled(not locked)
        self.remove_srt_btn.setEnabled(not locked)
        self.drop_area.setEnabled(not locked)

    def _browse_file(self) -> None:
        if self.is_busy():
            return
        path, _ = QFileDialog.getOpenFileName(self, "", "", "SubRip Subtitle (*.srt)")
        if path:
            self._set_srt(path)

    def _set_srt(self, path: str) -> None:
        if self.is_busy():
            return
        if not path.lower().endswith(".srt"):
            return
        self.srt_path = path
        self.selected_name_label.setText(Path(path).name)
        self.drop_area.hide()
        self.selected_card.show()
        self.status_label.hide()
        self.status_label.setText("")

    def _clear_srt(self) -> None:
        if self.is_busy():
            return
        self.srt_path = None
        self.selected_card.hide()
        self.drop_area.show()
        self.result_card.hide()
        self.status_label.hide()
        self.status_label.setText("")
        self.translated_srt = None
        self.translated_target_lang = None

    def _start(self) -> None:
        if self.is_busy():
            return
        lang = self.settings.language
        self.status_label.hide()
        self.status_label.setText("")

        if not self.settings.api_key:
            self.status_label.setText(t("process.no_api_key", lang))
            self.status_label.show()
            return
        if not self.srt_path:
            self.status_label.setText(t("srt.no_file", lang))
            self.status_label.show()
            return

        self._state = JobState.PREPARING
        self._set_controls_locked(True)
        self.cancel_btn.setEnabled(True)
        self.cancel_btn.show()
        self.progress_bar.show()
        self.status_label.show()
        self.result_card.hide()

        src, tgt = self.dir_combo.currentData()
        worker = SrtTranslateWorker(
            api_key=self.settings.api_key,
            srt_path=self.srt_path,
            source_lang=src,
            target_lang=tgt,
            on_tokens=self.usage.add,
        )
        job_id = worker.job_id
        self.worker = worker
        self._active_job_id = job_id
        self._state = JobState.RUNNING

        worker.progress_detail.connect(lambda k, p, jid=job_id: self._on_progress_detail(jid, k, p))
        worker.finished_result.connect(lambda payload, jid=job_id: self._on_finished_result(jid, payload))
        worker.failed.connect(lambda msg, jid=job_id: self._on_failed(jid, msg))
        worker.cancelled.connect(lambda jid=job_id: self._on_cancelled(jid))
        worker.finished.connect(lambda w=worker: self._on_worker_thread_finished(w))
        worker.start()

    def _cancel(self) -> None:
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

    def _on_finished_result(self, job_id: str, payload: dict) -> None:
        if job_id != self._active_job_id or self._state != JobState.RUNNING:
            return
        self._state = JobState.COMPLETED
        srt_text = payload["srt_translated"]
        tgt_lang = payload["target_lang"]  # Always use job-captured config, never live combo!
        src_lang = payload["source_lang"]

        self.translated_srt = srt_text
        self.translated_target_lang = tgt_lang
        self.progress_bar.hide()
        self.cancel_btn.hide()
        self._set_controls_locked(False)
        self.status_label.hide()

        self.result_view.set_bidi_text(srt_text, tgt_lang)
        self.result_card.show()
        self.banner.show_message(t("process.success", self.settings.language))

        if self.history is not None:
            self.history.add(
                kind="srt",
                filename=payload.get("filename") or "subtitles.srt",
                source_lang=src_lang,
                words_per_line=self.settings.words_per_line,
                original_text=payload.get("original_text", ""),
                translated_text=payload.get("translated_text", ""),
                srt_source=payload.get("srt_source", ""),
                srt_translated=srt_text,
            )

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

    def _on_worker_thread_finished(self, worker: SrtTranslateWorker) -> None:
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

    def _download(self) -> None:
        if not self.translated_srt:
            return
        path, _ = QFileDialog.getSaveFileName(self, "", "translated.srt", "SubRip Subtitle (*.srt)")
        if path:
            try:
                Path(path).write_text(self.translated_srt, encoding="utf-8-sig")
            except OSError as exc:
                self.banner.show_message(
                    f"{t('process.save_error', self.settings.language)} {exc}", 3500, kind="error"
                )

    def shutdown(self, timeout_ms: int = 3000) -> bool:
        workers: List[SrtTranslateWorker] = []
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
