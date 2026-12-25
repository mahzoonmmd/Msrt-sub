"""Basic import and smoke tests that validate core modules load cleanly."""
from __future__ import annotations

import importlib


def test_core_modules_importable():
    for name in (
        "app.config",
        "app.ffmpeg_utils",
        "app.gemini_client",
        "app.history",
        "app.i18n",
        "app.srt_utils",
        "app.styles",
        "app.workers",
    ):
        mod = importlib.import_module(name)
        assert mod is not None


def test_i18n_core_keys_have_both_languages():
    from app.i18n import STRINGS

    for key, translations in STRINGS.items():
        assert "en" in translations and translations["en"].strip(), f"Missing en for {key}"
        assert "fa" in translations and translations["fa"].strip(), f"Missing fa for {key}"
