"""
main.py
-------
MSRT entry point. Run with `python main.py` during development, or pass
`--smoke-test` to execute a deterministic bounded startup self-check (used
by CI and packaging validation).

To build a distributable package:
  - Windows: `python build_windows.py` -> dist/MSRT.exe (see installer/setup.iss
    for the Inno Setup installer)
  - macOS:   `python build_macos.py`   -> dist/MSRT.app + dist/MSRT.dmg
    (must run on macOS; see .github/workflows/build-macos.yml)
"""
from __future__ import annotations

import argparse
import platform
import sys

from PyQt6.QtCore import QTimer
from PyQt6.QtGui import QFontDatabase
from PyQt6.QtWidgets import QApplication

from app.config import get_resource_path
from app.logging_config import configure_logging, get_logger
from app.srt_utils import Segment, SegmentIndex, parse_srt, rechunk_by_words, segments_to_srt
from ui.main_window import APP_VERSION, MainWindow


def _load_bundled_fonts() -> None:
    """Register the bundled Vazirmatn (Persian) font family if present."""
    fonts_dir = get_resource_path("resources/fonts")
    if fonts_dir.exists():
        for font_file in fonts_dir.glob("*.ttf"):
            QFontDatabase.addApplicationFont(str(font_file))


def _run_smoke_test(app: QApplication) -> int:
    """Deterministic bounded startup check verifying core subsystems and UI init."""
    log = get_logger("msrt.smoke")
    try:
        # 1. Core SRT + indexing pipeline check (no API/network/media needed).
        sample = [
            Segment(0.0, 2.5, "Hello world from MSRT smoke test"),
            Segment(3.0, 5.5, "سلام دنیا — تست سلامت برنامه"),
        ]
        srt = segments_to_srt(sample)
        reparsed = parse_srt(srt, strict=True)
        if len(reparsed) != 2 or reparsed[1].text != sample[1].text:
            raise RuntimeError("SRT round-trip self-check failed.")
        rechunked = rechunk_by_words(reparsed, 3)
        idx = SegmentIndex(rechunked)
        if idx.find_active(0.1) != 0:
            raise RuntimeError("SegmentIndex lookup self-check failed.")

        # 2. Construct MainWindow cleanly (suppressing modal onboarding dialog).
        window = MainWindow(enable_onboarding=False)
        if window.stack.count() != 5:
            raise RuntimeError(f"Expected 5 UI pages, got {window.stack.count()}.")

        # Verify event loop starts and closes cleanly within bounded time.
        QTimer.singleShot(50, window.close)
        QTimer.singleShot(100, app.quit)
        rc = app.exec()
        log.info("Smoke test passed cleanly (rc=%d).", rc)
        print("MSRT smoke test OK")
        return rc
    except Exception as exc:  # noqa: BLE001
        log.exception("Smoke test failed.")
        print(f"MSRT smoke test FAILED: {exc}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--smoke-test", action="store_true")
    parser.add_argument("--debug", action="store_true")
    args, qt_args = parser.parse_known_args(sys.argv[1:] if argv is None else argv)

    log_path = configure_logging(debug=True if args.debug else None)
    log = get_logger("msrt.main")
    log.info(
        "Starting MSRT %s on %s (Python %s, log=%s)",
        APP_VERSION,
        platform.platform(),
        sys.version.split()[0],
        log_path.name if log_path else "disabled",
    )

    app = QApplication([sys.argv[0], *qt_args])
    app.setApplicationName("MSRT")
    app.setOrganizationName("MSRT")
    _load_bundled_fonts()

    if args.smoke_test:
        return _run_smoke_test(app)

    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
