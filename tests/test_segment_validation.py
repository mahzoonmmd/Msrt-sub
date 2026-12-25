"""Unit tests for centralized AI-generated segment and timestamp validation."""
from __future__ import annotations

import math

import pytest

from app.validation import (
    CHUNK_END_TOLERANCE_SECONDS,
    SegmentValidationError,
    validate_transcription_items,
)


def test_empty_list_is_valid_silent_chunk():
    src, tr, report = validate_transcription_items(
        [], chunk_start_seconds=600.0, chunk_duration_seconds=600.0
    )
    assert src == []
    assert tr == []
    assert report.total_raw == 0
    assert report.rejected_count == 0


def test_non_list_input_raises():
    with pytest.raises(SegmentValidationError):
        validate_transcription_items({"start": 0, "end": 1}, chunk_duration_seconds=10.0)


@pytest.mark.parametrize(
    "bad_item",
    [
        {"start": float("nan"), "end": 2.0, "original": "a", "translated": "ب"},
        {"start": 0.0, "end": float("inf"), "original": "a", "translated": "ب"},
        {"start": float("-inf"), "end": 2.0, "original": "a", "translated": "ب"},
        {"start": -1.0, "end": 2.0, "original": "a", "translated": "ب"},
        {"start": 3.0, "end": 2.0, "original": "a", "translated": "ب"},  # reversed
        {"start": 2.0, "end": 2.0, "original": "a", "translated": "ب"},  # zero length
        {"start": "0.0", "end": "2.0", "original": "a", "translated": "ب"},  # string
        {"start": True, "end": 2.0, "original": "a", "translated": "ب"},  # bool
        {"start": 0.0, "end": 2.0, "original": "   ", "translated": "ب"},  # empty original
        {"start": 0.0, "end": 2.0, "original": "hello", "translated": ""},  # empty translated
        {"start": 0.0, "end": 999.0, "original": "oversized", "translated": "بزرگ"},  # severe overshoot
        {"start": 65.0, "end": 68.0, "original": "past chunk", "translated": "خارج"},
        "not-a-dict",
    ],
)
def test_all_malformed_single_item_rejected_as_error(bad_item):
    with pytest.raises(SegmentValidationError):
        validate_transcription_items(
            [bad_item], chunk_start_seconds=0.0, chunk_duration_seconds=60.0
        )


def test_minor_end_rounding_overshoot_clamped_within_tolerance():
    items = [
        {"start": 0.0, "end": 5.0, "original": "One", "translated": "یک"},
        {
            "start": 58.0,
            "end": 60.0 + CHUNK_END_TOLERANCE_SECONDS * 0.6,
            "original": "Two",
            "translated": "دو",
        },
    ]
    src, tr, report = validate_transcription_items(
        items, chunk_start_seconds=120.0, chunk_duration_seconds=60.0
    )
    assert len(src) == 2
    assert report.repaired_count == 1
    assert report.rejected_count == 0
    assert src[1].start == pytest.approx(178.0)
    assert src[1].end == pytest.approx(180.0)
    assert tr[1].end == pytest.approx(180.0)


def test_severe_overshoot_is_rejected_not_clamped():
    items = [
        {"start": 0.0, "end": 3.0, "original": "Good 1", "translated": "خوب ۱"},
        {"start": 4.0, "end": 7.0, "original": "Good 2", "translated": "خوب ۲"},
        {"start": 8.0, "end": 95.0, "original": "Severe", "translated": "اشتباه"},
    ]
    src, tr, report = validate_transcription_items(
        items, chunk_start_seconds=0.0, chunk_duration_seconds=60.0
    )
    assert len(src) == 2
    assert report.rejected_count == 1
    assert report.repaired_count == 0
    assert [s.text for s in src] == ["Good 1", "Good 2"]


def test_majority_malformed_chunk_raises_instead_of_silently_dropping():
    items = [
        {"start": 0.0, "end": 2.0, "original": "Only valid", "translated": "معتبر"},
        {"start": 5.0, "end": 3.0, "original": "Bad 1", "translated": "بد ۱"},
        {"start": -2.0, "end": 1.0, "original": "Bad 2", "translated": "بد ۲"},
    ]
    with pytest.raises(SegmentValidationError):
        validate_transcription_items(items, chunk_duration_seconds=60.0)


def test_overlapping_cues_preserved_and_out_of_order_sorted():
    items = [
        {"start": 5.0, "end": 9.0, "original": "Speaker B", "translated": "گوینده ب"},
        {"start": 1.0, "end": 6.5, "original": "Speaker A", "translated": "گوینده الف"},
    ]
    src, tr, report = validate_transcription_items(
        items, chunk_start_seconds=10.0, chunk_duration_seconds=30.0
    )
    assert len(src) == 2
    assert report.rejected_count == 0
    assert src[0].text == "Speaker A"
    assert src[0].start == pytest.approx(11.0)
    assert src[0].end == pytest.approx(16.5)
    assert src[1].text == "Speaker B"
    assert src[1].start == pytest.approx(15.0)
    assert src[1].end == pytest.approx(19.0)
    assert [(s.start, s.end) for s in src] == [(s.start, s.end) for s in tr]


def test_exact_duplicate_cues_deduplicated():
    dup = {"start": 1.0, "end": 3.0, "original": "Hello", "translated": "سلام"}
    src, tr, report = validate_transcription_items(
        [dup, dup], chunk_start_seconds=0.0, chunk_duration_seconds=10.0
    )
    assert len(src) == 1
    assert len(tr) == 1
    assert report.deduplicated_count == 1


def test_media_end_bounds_enforced():
    items = [
        {"start": 0.0, "end": 2.0, "original": "Valid", "translated": "معتبر"},
        {"start": 2.5, "end": 4.0, "original": "Valid2", "translated": "معتبر۲"},
        {"start": 8.0, "end": 12.0, "original": "Beyond media", "translated": "فراتر"},
    ]
    src, _, report = validate_transcription_items(
        items, chunk_start_seconds=100.0, chunk_duration_seconds=20.0, media_end_seconds=106.0
    )
    assert len(src) == 2
    assert report.rejected_count == 1
    assert all(math.isfinite(s.start) and s.end <= 106.0 for s in src)
