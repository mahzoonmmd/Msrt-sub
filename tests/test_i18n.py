"""Tests for English and Persian localization completeness and placeholder consistency."""
from __future__ import annotations

import re

from app.i18n import STRINGS, t

_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")


def test_all_i18n_keys_have_non_empty_en_and_fa_with_matching_placeholders():
    for key, entry in STRINGS.items():
        assert "en" in entry and isinstance(entry["en"], str) and entry["en"].strip(), f"Bad en for {key}"
        assert "fa" in entry and isinstance(entry["fa"], str) and entry["fa"].strip(), f"Bad fa for {key}"
        en_ph = set(_PLACEHOLDER_RE.findall(entry["en"]))
        fa_ph = set(_PLACEHOLDER_RE.findall(entry["fa"]))
        assert en_ph == fa_ph, f"Placeholder mismatch for {key}: en={en_ph}, fa={fa_ph}"


def test_i18n_lookup_fallback_behavior():
    assert t("nav.process", "en") == "Process Video"
    assert t("nav.process", "fa") == "پردازش ویدیو"
    assert t("unknown.key.example", "en") == "unknown.key.example"
