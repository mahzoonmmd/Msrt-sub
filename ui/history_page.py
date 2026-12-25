"""
history_page.py
----------------
Lists past processing runs with signature-cached refreshes (avoiding
unnecessary widget reconstruction), read-only detail inspection, and
safe error handling on export and deletion.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from app.config import Settings
from app.history import HistoryItem, HistoryStore
from app.i18n import t
from app.styles import DARK, LIGHT
from ui.icons import icon as get_icon
from ui.widgets import BidiTextEdit, Card, ElidedLabel, SuccessBanner, leading_alignment


class HistoryPage(QWidget):
    def __init__(
        self,
        settings: Settings,
        history: HistoryStore,
        banner: Optional[SuccessBanner] = None,
        parent=None,
    ):
        super().__init__(parent)
        self.settings = settings
        self.history = history
        self.banner = banner
        self.detail_item: Optional[HistoryItem] = None
        self._rendered_signature: Optional[tuple] = None
        self._build_ui()
        self.retranslate()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(32, 28, 32, 28)
        root.setSpacing(16)

        self.title = QLabel()
        self.title.setObjectName("PageTitle")
        root.addWidget(self.title)

        # --- Empty state ---
        self.empty_wrap = QWidget()
        empty_layout = QVBoxLayout(self.empty_wrap)
        empty_layout.setContentsMargins(0, 40, 0, 40)
        empty_layout.setSpacing(8)
        empty_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_icon_label = QLabel()
        self.empty_icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label = QLabel()
        self.empty_label.setObjectName("HelperText")
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty_layout.addWidget(self.empty_icon_label)
        empty_layout.addWidget(self.empty_label)
        self.empty_wrap.hide()
        root.addWidget(self.empty_wrap)

        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(self.scroll.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list_container = QWidget()
        self.list_layout = QVBoxLayout(self.list_container)
        self.list_layout.setContentsMargins(0, 0, 0, 0)
        self.list_layout.setSpacing(8)
        self.list_layout.addStretch()
        self.scroll.setWidget(self.list_container)
        root.addWidget(self.scroll, stretch=1)

        # detail panel (shown when a row's "view" is clicked)
        self.detail_card = Card()
        detail_layout = QVBoxLayout(self.detail_card)
        detail_layout.setContentsMargins(18, 16, 18, 18)
        detail_layout.setSpacing(12)

        detail_header = QHBoxLayout()
        self.detail_title = QLabel()
        self.detail_title.setObjectName("FieldLabel")
        self.detail_close_btn = QPushButton()
        self.detail_close_btn.setObjectName("IconButton")
        self.detail_close_btn.setFixedSize(26, 26)
        self.detail_close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.detail_close_btn.clicked.connect(self._close_detail)
        detail_header.addWidget(self.detail_title)
        detail_header.addStretch()
        detail_header.addWidget(self.detail_close_btn)
        detail_layout.addLayout(detail_header)

        self.detail_tabs = QTabWidget()
        self.detail_original = BidiTextEdit()
        self.detail_translation = BidiTextEdit()
        self.detail_tabs.addTab(self.detail_original, "")
        self.detail_tabs.addTab(self.detail_translation, "")
        detail_layout.addWidget(self.detail_tabs)

        detail_actions = QHBoxLayout()
        self.detail_download_en_btn = QPushButton()
        self.detail_download_fa_btn = QPushButton()
        for b in (self.detail_download_en_btn, self.detail_download_fa_btn):
            b.setObjectName("SecondaryButton")
            b.setCursor(Qt.CursorShape.PointingHandCursor)
        self.detail_download_en_btn.clicked.connect(lambda: self._download("en"))
        self.detail_download_fa_btn.clicked.connect(lambda: self._download("fa"))
        detail_actions.addWidget(self.detail_download_en_btn)
        detail_actions.addWidget(self.detail_download_fa_btn)
        detail_actions.addStretch()
        detail_layout.addLayout(detail_actions)

        self.detail_card.hide()
        root.addWidget(self.detail_card)

    def retranslate(self) -> None:
        lang = self.settings.language
        lead_align = leading_alignment(lang == "fa")
        self.title.setText(t("nav.history", lang))
        self.title.setAlignment(lead_align)
        self.detail_title.setAlignment(lead_align)
        self.empty_label.setText(t("history.empty", lang))
        self.detail_tabs.setTabText(0, t("process.tab_original", lang))
        self.detail_tabs.setTabText(1, t("process.tab_translation", lang))
        self.detail_download_en_btn.setText(t("process.download_en", lang))
        self.detail_download_fa_btn.setText(t("process.download_fa", lang))
        self._apply_icon_colors()
        if self.detail_item:
            self.detail_title.setText(self.detail_item.filename)
        self.refresh(force=True)

    def _apply_icon_colors(self) -> None:
        c = DARK if self.settings.theme == "dark" else LIGHT
        self.empty_icon_label.setPixmap(get_icon("clock", color=c["text_tertiary"], size=32).pixmap(32, 32))
        self.detail_close_btn.setIcon(get_icon("close", color=c["text_secondary"], size=13))
        self.detail_download_en_btn.setIcon(get_icon("download", color=c["text"], size=13))
        self.detail_download_fa_btn.setIcon(get_icon("download", color=c["text"], size=13))

    def apply_theme(self) -> None:
        self._apply_icon_colors()
        self.refresh(force=True)

    def refresh(self, *, force: bool = False) -> None:
        lang = self.settings.language
        sig = (self.history.version, self.settings.theme, lang)
        if not force and sig == self._rendered_signature:
            return
        self._rendered_signature = sig

        c = DARK if self.settings.theme == "dark" else LIGHT
        lead_align = leading_alignment(lang == "fa")
        while self.list_layout.count() > 1:
            item = self.list_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

        items = self.history.all()
        self.empty_wrap.setVisible(len(items) == 0)
        self.scroll.setVisible(len(items) > 0)

        for item in items:
            row = Card()
            row.setObjectName("HistoryRow")
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(14, 10, 14, 10)
            row_layout.setSpacing(12)

            kind_icon = QLabel()
            kind_icon.setFixedSize(18, 18)
            kind_icon.setPixmap(
                get_icon(
                    "film" if item.kind == "video" else "file-text",
                    color=c["text_tertiary"],
                    size=16,
                ).pixmap(16, 16)
            )
            row_layout.addWidget(kind_icon)

            info = QVBoxLayout()
            info.setSpacing(2)
            name_label = ElidedLabel(item.filename)
            name_label.setObjectName("FieldLabel")
            name_label.setAlignment(lead_align)
            meta_label = QLabel(f"{item.timestamp_display}  ·  {item.source_lang.upper()}")
            meta_label.setObjectName("MetaText")
            meta_label.setAlignment(lead_align)
            info.addWidget(name_label)
            info.addWidget(meta_label)
            row_layout.addLayout(info, stretch=1)

            view_btn = QPushButton()
            view_btn.setObjectName("IconButton")
            view_btn.setFixedSize(30, 30)
            view_btn.setToolTip(t("history.open", lang))
            view_btn.setIcon(get_icon("eye", color=c["text_secondary"], size=15))
            view_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            view_btn.clicked.connect(lambda _, i=item: self._view(i))

            delete_btn = QPushButton()
            delete_btn.setObjectName("IconButton")
            delete_btn.setFixedSize(30, 30)
            delete_btn.setToolTip(t("history.delete", lang))
            delete_btn.setIcon(get_icon("trash", color=c["danger"], size=15))
            delete_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            delete_btn.clicked.connect(lambda _, i=item: self._delete(i))

            row_layout.addWidget(view_btn)
            row_layout.addWidget(delete_btn)

            self.list_layout.insertWidget(self.list_layout.count() - 1, row)

    def _view(self, item: HistoryItem) -> None:
        fresh = self.history.get(item.id) or item
        self.detail_item = fresh
        self.detail_title.setText(fresh.filename)
        self.detail_original.set_bidi_text(fresh.original_text, fresh.source_lang)
        target_lang = "fa" if fresh.source_lang == "en" else "en"
        self.detail_translation.set_bidi_text(fresh.translated_text, target_lang)
        self.detail_card.show()

    def _close_detail(self) -> None:
        self.detail_card.hide()
        self.detail_item = None

    def _show_error(self, message: str) -> None:
        if self.banner is not None:
            self.banner.show_message(message, 4000, kind="error")
        else:
            QMessageBox.warning(self, "MSRT", message)

    def _download(self, which: str) -> None:
        if not self.detail_item:
            return
        item = self.detail_item
        content = item.srt_source if which == item.source_lang else item.srt_translated
        default_name = f"subtitles_{which}.srt"
        path, _ = QFileDialog.getSaveFileName(self, "", default_name, "SubRip Subtitle (*.srt)")
        if path:
            try:
                Path(path).write_text(content, encoding="utf-8-sig")
            except OSError as exc:
                self._show_error(f"{t('process.save_error', self.settings.language)} {exc}")

    def _delete(self, item: HistoryItem) -> None:
        lang = self.settings.language
        reply = QMessageBox.question(
            self,
            "",
            t("history.confirm_delete", lang),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply == QMessageBox.StandardButton.Yes:
            try:
                self.history.delete(item.id)
            except OSError as exc:
                self._show_error(f"{t('history.delete_error', lang)} {exc}")
                return
            if self.detail_item and self.detail_item.id == item.id:
                self.detail_card.hide()
                self.detail_item = None
            self.refresh()
