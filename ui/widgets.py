"""
widgets.py
----------
Small reusable widgets shared across pages.

BidiTextEdit is the key piece for readability: when Persian and English
share a line, we render the content as HTML with
`unicode-bidi: plaintext` so Qt's text engine applies the standard
Unicode Bidirectional Algorithm per line instead of forcing one global
direction — Persian stays right-to-left, embedded English/numbers stay
left-to-right and reading order never scrambles.
"""
from __future__ import annotations

import html as htmlmod

from PyQt6.QtCore import Qt, QPropertyAnimation, QTimer, pyqtSignal
from PyQt6.QtGui import (
    QDragEnterEvent, QDropEvent, QPixmap, QPainter, QPainterPath, QColor,
    QPalette, QTextCursor, QTextCharFormat,
)
from PyQt6.QtWidgets import (
    QComboBox, QLabel, QVBoxLayout, QPushButton,
    QGraphicsOpacityEffect, QSizePolicy, QStyle, QStyleOptionComboBox,
    QTextEdit, QFrame,
)

from ui.icons import icon as get_icon, pixmap as get_pixmap

RTL_LANGS = {"fa", "ar", "he", "ur"}


def leading_alignment(is_rtl: bool) -> Qt.AlignmentFlag:
    """Physical leading-edge alignment (right in RTL, left in LTR).

    Combining AlignAbsolute prevents Qt from mirroring AlignRight into
    AlignTrailing (physical left) under RightToLeft layouts or letting
    leading ASCII/digits pull a label to the opposite edge.
    """
    horiz = Qt.AlignmentFlag.AlignRight if is_rtl else Qt.AlignmentFlag.AlignLeft
    return horiz | Qt.AlignmentFlag.AlignAbsolute | Qt.AlignmentFlag.AlignVCenter


def trailing_alignment(is_rtl: bool) -> Qt.AlignmentFlag:
    """Physical trailing-edge alignment (left in RTL, right in LTR)."""
    horiz = Qt.AlignmentFlag.AlignLeft if is_rtl else Qt.AlignmentFlag.AlignRight
    return horiz | Qt.AlignmentFlag.AlignAbsolute | Qt.AlignmentFlag.AlignVCenter


def is_probably_rtl(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if 0x0590 <= code <= 0x08FF or 0xFB1D <= code <= 0xFDFF or 0xFE70 <= code <= 0xFEFF:
            return True
    return False


def bidi_html(text: str, lang_hint: str | None = None) -> str:
    """Wrap plain or SRT text as bidi-safe HTML for display in a QTextEdit."""
    is_rtl = lang_hint in RTL_LANGS or (lang_hint is None and is_probably_rtl(text))
    base_dir = "rtl" if is_rtl else "ltr"
    align = "right" if is_rtl else "left"
    font_family = "'Vazirmatn','Segoe UI','Tahoma',sans-serif" if is_rtl else "'Segoe UI','Vazirmatn',sans-serif"
    if not text:
        return (
            f'<p align="{align}" dir="{base_dir}" style="direction:{base_dir}; '
            f'text-align:{align}; font-family:{font_family}; line-height:1.85; '
            f'font-size:14px; margin:2px 0; padding:4px 6px;">&nbsp;</p>'
        )

    is_srt_blob = "-->" in text
    lines = text.splitlines()
    blocks: list[str] = [
        "<style>"
        f"p{{font-family:{font_family};line-height:1.8;font-size:14px;margin:1px 0;padding:1px 6px;}}"
        "p.meta{font-family:'Segoe UI',monospace;font-size:12px;opacity:0.7;margin:2px 0 0 0;}"
        "</style>"
    ]
    for line in lines:
        stripped = line.strip()
        if not stripped:
            blocks.append(f'<p align="{align}" dir="{base_dir}">&nbsp;</p>')
            continue
        escaped = htmlmod.escape(line)
        if is_srt_blob and ("-->" in line or stripped.isdigit()):
            blocks.append(f'<p class="meta" align="{align}" dir="ltr">{escaped}</p>')
        else:
            line_rtl = is_rtl if lang_hint is not None else is_probably_rtl(line)
            l_dir = "rtl" if line_rtl else "ltr"
            l_align = "right" if line_rtl else "left"
            blocks.append(f'<p align="{l_align}" dir="{l_dir}">{escaped}</p>')
    return "".join(blocks)


_BIDI_STYLESHEET = (
    "<style>"
    "p{font-family:'Vazirmatn','Segoe UI','Tahoma',sans-serif;"
    "line-height:1.85;font-size:14px;margin:2px 0;padding:5px 8px;border-radius:6px;}"
    "</style>"
)


def _bidi_paragraph(text: str, lang_hint: str | None) -> str:
    """One bidi-safe <p> — used so each cue becomes its own QTextBlock,
    which lets highlight_index() and click-to-seek target it precisely."""
    is_rtl = lang_hint in RTL_LANGS or (lang_hint is None and is_probably_rtl(text))
    base_dir = "rtl" if is_rtl else "ltr"
    align = "right" if is_rtl else "left"
    escaped = htmlmod.escape(text).replace("\n", "<br/>") if text else "&nbsp;"
    return f'<p align="{align}" dir="{base_dir}">{escaped}</p>'


class BidiTextEdit(QTextEdit):
    """Read-only rich text viewer tuned for mixed Persian/English content.
    Can render as one flowing block (set_bidi_text) or as one paragraph
    per subtitle cue (set_segments) so a specific line can be highlighted
    in sync with video playback (highlight_index) and clicked to seek.
    """

    cue_clicked = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setReadOnly(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self._segment_count = 0
        self._highlighted_index = -1

    def loadResource(self, type_: int, name):  # noqa: N802
        """Block external/local resource loading from rich-text HTML for security."""
        return None

    def mousePressEvent(self, event) -> None:  # noqa: N802
        super().mousePressEvent(event)
        if self._segment_count > 0 and event.button() == Qt.MouseButton.LeftButton:
            cursor = self.cursorForPosition(event.position().toPoint())
            idx = cursor.blockNumber()
            if 0 <= idx < self._segment_count:
                self.cue_clicked.emit(idx)

    def _apply_doc_direction(self, is_rtl: bool) -> None:
        direction = Qt.LayoutDirection.RightToLeft if is_rtl else Qt.LayoutDirection.LeftToRight
        align = (
            (Qt.AlignmentFlag.AlignRight if is_rtl else Qt.AlignmentFlag.AlignLeft)
            | Qt.AlignmentFlag.AlignAbsolute
        )
        self.setLayoutDirection(direction)
        opt = self.document().defaultTextOption()
        opt.setTextDirection(direction)
        opt.setAlignment(align)
        self.document().setDefaultTextOption(opt)

    def set_bidi_text(self, text: str, lang_hint: str | None = None) -> None:
        is_rtl = lang_hint in RTL_LANGS or (lang_hint is None and is_probably_rtl(text))
        self._apply_doc_direction(is_rtl)
        self.setHtml(bidi_html(text, lang_hint))
        self._segment_count = 0
        self._highlighted_index = -1

    def set_segments(self, segments, lang_hint: str | None = None) -> None:
        """Render one paragraph per segment (same order), enabling
        highlight_index() and click-to-seek to target an exact cue."""
        sample_text = segments[0].text if segments else ""
        is_rtl = lang_hint in RTL_LANGS or (lang_hint is None and is_probably_rtl(sample_text))
        self._apply_doc_direction(is_rtl)
        parts = [_BIDI_STYLESHEET]
        if segments:
            parts.extend(_bidi_paragraph(seg.text, lang_hint) for seg in segments)
        else:
            parts.append(_bidi_paragraph("", lang_hint))
        self.setHtml("".join(parts))
        self._segment_count = len(segments)
        self._highlighted_index = -1
        self.setExtraSelections([])

    def highlight_index(self, index: int) -> None:
        """Highlight the paragraph at `index` (from the last set_segments
        call) and scroll it into view; pass -1 to clear the highlight."""
        if index == self._highlighted_index:
            return
        self._highlighted_index = index
        if index is None or index < 0 or index >= self._segment_count:
            self.setExtraSelections([])
            return

        block = self.document().findBlockByNumber(index)
        if not block.isValid():
            self.setExtraSelections([])
            return

        cursor = QTextCursor(block)
        cursor.select(QTextCursor.SelectionType.BlockUnderCursor)
        fmt = QTextCharFormat()
        fmt.setBackground(QColor(124, 124, 240, 55))
        selection = QTextEdit.ExtraSelection()
        selection.cursor = cursor
        selection.format = fmt
        self.setExtraSelections([selection])

        scroll_cursor = QTextCursor(block)
        self.setTextCursor(scroll_cursor)
        self.ensureCursorVisible()


class StyledComboBox(QComboBox):
    """QComboBox with a crisp QPainter chevron centered in its drop-down rect
    so arrow rendering is identical across Windows/macOS, Light/Dark, and LTR/RTL."""

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        opt = QStyleOptionComboBox()
        self.initStyleOption(opt)
        arrow_rect = self.style().subControlRect(
            QStyle.ComplexControl.CC_ComboBox,
            opt,
            QStyle.SubControl.SC_ComboBoxArrow,
            self,
        )
        if not arrow_rect.isValid():
            return
        color = self.palette().color(QPalette.ColorRole.Text)
        color.setAlphaF(0.65 if self.isEnabled() else 0.35)
        pix = get_pixmap("chevron-down", color=color.name(QColor.NameFormat.HexArgb), size=14, stroke=2.0)
        painter = QPainter(self)
        x = arrow_rect.x() + (arrow_rect.width() - pix.width()) // 2
        y = arrow_rect.y() + (arrow_rect.height() - pix.height()) // 2
        painter.drawPixmap(x, y, pix)
        painter.end()


class ElidedLabel(QLabel):
    """Single-line QLabel that middle-elides overflowing text (e.g. long filenames)
    without forcing horizontal scrollbars or pushing sibling action buttons off-screen."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self._full_text = text
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(0)
        if text:
            self.setToolTip(text)

    def setText(self, text: str) -> None:  # noqa: N802
        self._full_text = text
        self.setToolTip(text)
        self._update_elided()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._update_elided()

    def _update_elided(self) -> None:
        avail = max(40, self.width() - 4)
        elided = self.fontMetrics().elidedText(self._full_text, Qt.TextElideMode.ElideMiddle, avail)
        super().setText(elided)


class NavButton(QPushButton):
    def __init__(self, text: str, icon_name: str | None = None, parent=None):
        super().__init__(text, parent)
        self.setObjectName("NavButton")
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(38)
        self._icon_name = icon_name

    def set_icon_colors(self, normal: str, active: str) -> None:
        if not self._icon_name:
            return
        self.setIcon(get_icon(self._icon_name, color=active if self.isChecked() else normal, size=17))
        self.setIconSize(self.iconSize())


def rounded_pixmap(source_path, size: int, radius: int) -> QPixmap | None:
    """
    Load an image from disk and return a copy scaled to size x size and
    clipped to rounded corners. Returns None if the file can't be loaded
    (callers should fall back to a text logo in that case).
    """
    src = QPixmap(str(source_path))
    if src.isNull():
        return None
    src = src.scaled(
        size, size,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    x = max(0, (src.width() - size) // 2)
    y = max(0, (src.height() - size) // 2)
    src = src.copy(x, y, size, size)

    result = QPixmap(size, size)
    result.fill(Qt.GlobalColor.transparent)
    painter = QPainter(result)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(0.0, 0.0, float(size), float(size), radius, radius)
    painter.setClipPath(path)
    painter.drawPixmap(0, 0, src)
    painter.end()
    return result


class LogoWidget(QLabel):
    """App logo: rounded corners, with a graceful text fallback ('MSRT')
    if the image asset is missing. Shadow kept minimal/off by default —
    a professional desktop app doesn't need a glowing logo."""

    def __init__(self, source_path, size: int = 30, radius: int = 8, parent=None):
        super().__init__(parent)
        pixmap = rounded_pixmap(source_path, size, radius)
        if pixmap is not None:
            self.setPixmap(pixmap)
        else:
            self.setText("M")
            self.setStyleSheet("font-weight: 800; font-size: 14px;")
        self.setFixedSize(size, size)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)


class Card(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("Card")


class GradientCard(QFrame):
    """Kept as a distinct class for import compatibility; visually it's
    now a restrained accent-tinted panel (accent_soft bg + accent
    border) rather than a saturated full-bleed gradient block."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("SubtleCard")


class Divider(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("Divider")
        self.setFixedHeight(1)


class SuccessBanner(QLabel):
    """Fades in on show_message(), stays fully visible for a couple of
    seconds, then fades out slowly. `kind` controls the accent color
    ("success" or "error") via a QSS dynamic property."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("StatusBanner")
        self.setProperty("kind", "success")
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.hide()
        self._effect = QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self._effect)
        self._anim = QPropertyAnimation(self._effect, b"opacity")
        self._display_timer = QTimer(self)
        self._display_timer.setSingleShot(True)
        self._display_timer.timeout.connect(self._fade_out)
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)

    def show_message(self, text: str, duration_ms: int = 2000, kind: str = "success") -> None:
        self._display_timer.stop()
        self._hide_timer.stop()
        self.setText(text)
        self.setProperty("kind", kind)
        self.style().unpolish(self)
        self.style().polish(self)
        self.show()
        self._effect.setOpacity(0.0)
        self._anim.stop()
        self._anim.setDuration(200)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.start()
        self._display_timer.start(duration_ms)

    def _fade_out(self) -> None:
        self._anim.stop()
        self._anim.setDuration(900)  # slow, gentle fade-out
        self._anim.setStartValue(1.0)
        self._anim.setEndValue(0.0)
        self._anim.start()
        self._hide_timer.start(900)


class DropArea(QFrame):
    """Drag & drop target that also opens a file dialog on click."""

    file_dropped = pyqtSignal(str)
    clicked = pyqtSignal()

    def __init__(self, title: str, subtitle: str, parent=None):
        super().__init__(parent)
        self.setObjectName("DropArea")
        self.setAcceptDrops(True)
        self.setMinimumHeight(168)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setProperty("dragActive", False)

        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.setSpacing(10)

        self.icon_label = QLabel()
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.icon_label.setStyleSheet("background: transparent;")
        layout.addWidget(self.icon_label)

        self.title_label = QLabel(title)
        self.title_label.setObjectName("FieldLabel")
        self.title_label.setStyleSheet("background: transparent;")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.subtitle_label = QLabel(subtitle)
        self.subtitle_label.setObjectName("MetaText")
        self.subtitle_label.setStyleSheet("background: transparent;")
        self.subtitle_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        layout.addWidget(self.title_label)
        layout.addWidget(self.subtitle_label)

    def set_icon(self, name: str, color: str, size: int = 26) -> None:
        self.icon_label.setPixmap(get_icon(name, color=color, size=size).pixmap(size, size))

    def set_texts(self, title: str, subtitle: str) -> None:
        self.title_label.setText(title)
        self.subtitle_label.setText(subtitle)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        self.clicked.emit()
        super().mousePressEvent(event)

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            self.setProperty("dragActive", True)
            self.style().unpolish(self)
            self.style().polish(self)
            event.acceptProposedAction()

    def dragLeaveEvent(self, event) -> None:  # noqa: N802
        self.setProperty("dragActive", False)
        self.style().unpolish(self)
        self.style().polish(self)

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        self.setProperty("dragActive", False)
        self.style().unpolish(self)
        self.style().polish(self)
        urls = event.mimeData().urls()
        if urls:
            self.file_dropped.emit(urls[0].toLocalFile())
