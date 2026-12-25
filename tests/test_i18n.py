"""Tests for English and Persian localization completeness and RTL stylesheet rules."""
from __future__ import annotations

import re

from app.i18n import STRINGS, t
from app.styles import FONT_STACK_LTR, FONT_STACK_RTL, build_stylesheet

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


def test_usage_detail_formatting_en_and_fa():
    en_text = t("settings.usage_detail", "en").format(used=12_450, limit=400_000, hours=23, minutes=59)
    fa_text = t("settings.usage_detail", "fa").format(used=12_450, limit=400_000, hours=23, minutes=59)
    assert "12,450" in en_text and "400,000" in en_text and "23h 59m" in en_text
    assert "12,450" in fa_text and "400,000" in fa_text and "23 ساعت و 59 دقیقه" in fa_text


def test_build_stylesheet_flips_directional_rules_for_rtl():
    ltr_css = build_stylesheet("light", rtl=False)
    rtl_css = build_stylesheet("light", rtl=True)
    dark_rtl_css = build_stylesheet("dark", rtl=True)

    assert FONT_STACK_LTR in ltr_css
    assert FONT_STACK_RTL in rtl_css
    assert FONT_STACK_RTL in dark_rtl_css

    assert "border-right: 1px solid" in ltr_css
    assert "border-left: 1px solid" in rtl_css
    assert "margin-right: 18px; margin-left: 0px;" in ltr_css
    assert "margin-left: 18px; margin-right: 0px;" in rtl_css
    assert "border-left: 2px solid" in ltr_css
    assert "border-right: 2px solid" in rtl_css
