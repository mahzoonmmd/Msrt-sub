"""Unit, regression, and Hypothesis property-based tests for SRT parsing, serialization, re-chunking, and lookup."""
from __future__ import annotations

from hypothesis import given, settings as hyp_settings, strategies as st
import pytest

from app.srt_utils import (
    Segment,
    SegmentIndex,
    SrtParseError,
    decode_srt_bytes,
    find_active_segment_index,
    format_timestamp_ms,
    parse_srt,
    parse_srt_detailed,
    parse_timestamp_ms,
    rechunk_by_words,
    segments_to_srt,
    strip_timestamps,
)


# ------------------------------------------------------------------ #
# Timestamp parsing & formatting
# ------------------------------------------------------------------ #

def test_parse_timestamp_valid_variants():
    assert parse_timestamp_ms("00:00:00,000") == 0
    assert parse_timestamp_ms("00:01:02,345") == 62_345
    assert parse_timestamp_ms("00:01:02.345") == 62_345
    assert parse_timestamp_ms("125:59:59,999") == (125 * 3600 + 59 * 60 + 59) * 1000 + 999
    # Right-padding fractional milliseconds: ",5" == 500ms, ",25" == 250ms, ",05" == 50ms
    assert parse_timestamp_ms("00:00:01,5") == 1500
    assert parse_timestamp_ms("00:00:01,25") == 1250
    assert parse_timestamp_ms("00:00:01,05") == 1050


@pytest.mark.parametrize(
    "bad_ts",
    [
        "",
        "NOT_A_TIME",
        "00:00:01,000extra",
        "00:60:00,000",
        "00:00:60,000",
        "-00:00:01,000",
        "00:00:01,1234",
        "00:00:01",
    ],
)
def test_malformed_timestamps_raise_instead_of_returning_zero(bad_ts: str):
    """F-006 regression: malformed timestamps must never silently become 0.0."""
    with pytest.raises(ValueError):
        parse_timestamp_ms(bad_ts)


def test_strict_timestamp_rejects_dot_and_short_ms():
    with pytest.raises(ValueError):
        parse_timestamp_ms("00:00:01.500", strict=True)
    with pytest.raises(ValueError):
        parse_timestamp_ms("00:00:01,5", strict=True)


# ------------------------------------------------------------------ #
# SRT parsing & serialization fidelity
# ------------------------------------------------------------------ #

def test_multiline_persian_and_mixed_rtl_ltr_preserved():
    """F-006 regression: multiline cues and Persian ZWNJ / formatting tags must be preserved."""
    srt = (
        "\ufeff1\r\n"
        "00:00:01,250 --> 00:00:04,750 X1:10 X2:200 Y1:20 Y2:80\r\n"
        "<i>سلام دنیا — می‌خواهم تست کنم</i>\r\n"
        "Line 2 with Python 3.12 and 2026\r\n"
        "\r\n"
        "2\r\n"
        "01:30:05,005 --> 01:30:08,000\r\n"
        "{\\an8}خط سوم فارسی\r\n"
    )
    res = parse_srt_detailed(srt, strict=True)
    assert len(res.segments) == 2
    assert res.skipped_blocks == 0

    seg0 = res.segments[0]
    assert seg0.index == 1
    assert seg0.start_ms == 1250
    assert seg0.end_ms == 4750
    assert seg0.settings == "X1:10 X2:200 Y1:20 Y2:80"
    assert seg0.text == "<i>سلام دنیا — می‌خواهم تست کنم</i>\nLine 2 with Python 3.12 and 2026"
    assert "\u200c" in seg0.text

    seg1 = res.segments[1]
    assert seg1.start_ms == 5_405_005
    assert seg1.end_ms == 5_408_000
    assert seg1.text == "{\\an8}خط سوم فارسی"

    serialized = segments_to_srt(res.segments)
    reparsed = parse_srt(serialized, strict=True)
    assert [(s.start_ms, s.end_ms, s.text, s.settings) for s in reparsed] == [
        (s.start_ms, s.end_ms, s.text, s.settings) for s in res.segments
    ]


def test_tolerant_mode_skips_malformed_blocks_with_diagnostics_and_keeps_valid_cues():
    srt = (
        "1\nNOT_A_TIME --> ALSO_BAD\nBad block\n\n"
        "2\n00:00:05,000 --> 00:00:03,000\nReversed block\n\n"
        "3\nmissing arrow line\nBad separator\n\n"
        "00:00:10,000 --> 00:00:12,500\nMissing cue number but valid\n\n"
        "4\n00:00:15,000 --> 00:00:15,000\nZero duration cue\n\n"
        "4\n00:00:16,000 --> 00:00:18,000\nDuplicate cue number\n"
    )
    res = parse_srt_detailed(srt, strict=False)
    assert res.skipped_blocks == 3
    assert len(res.segments) == 3
    assert [s.text for s in res.segments] == [
        "Missing cue number but valid",
        "Zero duration cue",
        "Duplicate cue number",
    ]
    codes = {d.code for d in res.diagnostics}
    assert {"invalid_timestamp", "reversed_interval", "missing_separator", "missing_index", "zero_duration", "duplicate_index"} <= codes


def test_strict_mode_rejects_malformed_reversed_and_zero_duration():
    for bad in (
        "1\nBAD --> 00:00:02,000\nHi\n",
        "1\n00:00:05,000 --> 00:00:02,000\nReversed\n",
        "1\n00:00:02,000 --> 00:00:02,000\nZero\n",
        "1\nno separator here\nHi\n",
    ):
        with pytest.raises(SrtParseError) as exc_info:
            parse_srt_detailed(bad, strict=True)
        assert exc_info.value.diagnostics


def test_empty_file_and_empty_segments():
    assert parse_srt("") == []
    assert parse_srt("   \r\n\n  ") == []
    assert segments_to_srt([]) == ""


def test_double_cr_windows_line_endings_preserved():
    """Malformed Windows \\r\\r\\n line endings must not split timing lines from cue text."""
    srt = (
        "\ufeff1\r\r\n"
        "00:00:01,234 --> 00:00:04,567 X1:10 X2:200\r\r\n"
        "سلام خط اول\r\r\n"
        "خط دوم\r\r\n"
        "\r\r\n"
        "2\r\r\n"
        "00:00:05,000 --> 00:00:07,000\r\r\n"
        "Cue two\r\r\n"
    )
    segs = parse_srt(srt, strict=True)
    assert len(segs) == 2
    assert segs[0].text == "سلام خط اول\nخط دوم"
    assert segs[0].settings == "X1:10 X2:200"
    assert segs[1].text == "Cue two"


def test_decode_srt_bytes_variants_and_invalid_encoding():
    text = "1\n00:00:01,000 --> 00:00:02,000\nسلام\n"
    assert decode_srt_bytes(text.encode("utf-8"))[0] == text
    assert decode_srt_bytes(text.encode("utf-8-sig"))[0] == text
    assert decode_srt_bytes(text.encode("utf-16"))[0] == text

    with pytest.raises(SrtParseError):
        decode_srt_bytes(b"\x80\x81\xff\xfe invalid utf8")
    with pytest.raises(SrtParseError):
        decode_srt_bytes(b"abc\x00def")


def test_overlapping_imported_cues_preserved():
    srt = (
        "1\n00:00:01,000 --> 00:00:06,000\nSpeaker A\n\n"
        "2\n00:00:03,000 --> 00:00:05,000\nSpeaker B\n"
    )
    segs = parse_srt(srt, strict=True)
    assert len(segs) == 2
    assert segs[0].end_ms == 6000 and segs[1].start_ms == 3000
    back = parse_srt(segments_to_srt(segs), strict=True)
    assert [(s.start_ms, s.end_ms, s.text) for s in back] == [(s.start_ms, s.end_ms, s.text) for s in segs]


# ------------------------------------------------------------------ #
# Re-chunking correctness (F-007)
# ------------------------------------------------------------------ #

def test_rechunk_never_merges_across_silent_gaps_or_cue_boundaries():
    """F-007 regression: words across cues or long silences must NEVER be merged."""
    segs = [
        Segment(0.0, 2.0, "Hello world"),
        Segment(92.0, 95.0, "After long silence here"),
    ]
    out = rechunk_by_words(segs, 4)
    assert len(out) == 2
    assert out[0].text == "Hello world"
    assert out[0].start_ms == 0 and out[0].end_ms == 2000
    assert out[1].text == "After long silence here"
    assert out[1].start_ms == 92_000 and out[1].end_ms == 95_000


def test_rechunk_splits_long_cue_within_original_bounds_preserving_zwnj_and_punctuation():
    seg = Segment(10.0, 16.0, "من می‌خواهم امروز، برنامه‌نویسی فارسی را با دقت بیشتری یاد بگیرم!")
    out = rechunk_by_words([seg], 4)
    assert len(out) == 3
    assert " ".join(s.text for s in out) == seg.text
    assert "\u200c" in out[0].text
    assert out[0].start_ms == 10_000
    assert out[-1].end_ms == 16_000
    for prev, nxt in zip(out, out[1:], strict=False):
        assert prev.start_ms < prev.end_ms == nxt.start_ms < nxt.end_ms


def test_rechunk_ultra_short_cue_never_creates_zero_length_or_overshoot():
    seg = Segment(start=1.0, end=1.002, text="one two three four five six", start_ms=1000, end_ms=1002)
    out = rechunk_by_words([seg], 2)
    # 2ms span cannot fit 3 >=1ms sub-cues, so cue stays intact inside [1000, 1002].
    assert len(out) == 1
    assert out[0].start_ms == 1000 and out[0].end_ms == 1002


def test_rechunk_repeated_reapplication_from_canonical_is_deterministic():
    canonical = [
        Segment(0.0, 5.0, "One two three four five six seven eight"),
        Segment(8.0, 12.0, "Nine ten eleven twelve"),
    ]
    r1 = rechunk_by_words(canonical, 3)
    _ = rechunk_by_words(canonical, 7)
    r2 = rechunk_by_words(canonical, 3)
    assert [(s.start_ms, s.end_ms, s.text) for s in r1] == [(s.start_ms, s.end_ms, s.text) for s in r2]


def test_strip_timestamps():
    segs = [Segment(0.0, 1.0, "Hello"), Segment(1.0, 2.0, "  "), Segment(2.0, 3.0, "World")]
    assert strip_timestamps(segs) == "Hello\nWorld"


# ------------------------------------------------------------------ #
# Indexed active-cue lookup (F-012)
# ------------------------------------------------------------------ #

def test_segment_index_boundaries_gaps_and_seeking():
    segs = [
        Segment(1.0, 3.0, "Cue 0"),
        Segment(3.0, 5.0, "Cue 1"),
        Segment(8.0, 10.0, "Cue 2"),
    ]
    idx = SegmentIndex(segs)
    assert idx.find_active(0.0) == -1
    assert idx.find_active(0.999) == -1
    assert idx.find_active(1.0) == 0
    assert idx.find_active(2.5) == 0
    assert idx.find_active(3.0) == 1   # exact boundary transitions to Cue 1
    assert idx.find_active(4.999) == 1
    assert idx.find_active(5.0) == -1  # enters silent gap
    assert idx.find_active(6.5) == -1
    assert idx.find_active(8.0) == 2   # forward seek
    assert idx.find_active(2.0) == 0   # backward seek
    assert idx.find_active(10.0) == -1
    assert idx.find_active(float("nan")) == -1


def test_segment_index_overlapping_cues_explicit_semantics():
    """When cues overlap, latest-started active cue wins, falling back to still-active earlier cue."""
    segs = [
        Segment(0.0, 10.0, "Long Speaker A"),
        Segment(3.0, 5.0, "Short Speaker B"),
        Segment(12.0, 15.0, "Speaker C"),
    ]
    idx = SegmentIndex(segs)
    assert idx.find_active(2.0) == 0
    assert idx.find_active(3.0) == 1
    assert idx.find_active(4.5) == 1
    assert idx.find_active(5.0) == 0   # B ended; A is still active!
    assert idx.find_active(9.5) == 0
    assert idx.find_active(10.5) == -1
    assert idx.find_active(13.0) == 2
    assert find_active_segment_index(segs, 7.0) == 0


# ------------------------------------------------------------------ #
# Hypothesis property-based tests
# ------------------------------------------------------------------ #

_safe_word_alphabet = st.characters(
    whitelist_categories=("L", "N", "P"),
    blacklist_characters="\r\n\t\x00",
)

_cue_line_st = st.lists(
    st.text(alphabet=_safe_word_alphabet, min_size=1, max_size=12),
    min_size=1,
    max_size=8,
).map(lambda ws: " ".join(ws))

_cue_text_st = st.lists(_cue_line_st, min_size=1, max_size=3).map(lambda lines: "\n".join(lines))

_valid_segment_st = st.tuples(
    st.integers(min_value=0, max_value=500_000_000),  # up to ~138 hours!
    st.integers(min_value=1, max_value=60_000),
    _cue_text_st,
).map(lambda t: Segment(start=t[0] / 1000.0, end=(t[0] + t[1]) / 1000.0, text=t[2], start_ms=t[0], end_ms=t[0] + t[1]))


@hyp_settings(max_examples=75, deadline=None)
@given(st.integers(min_value=0, max_value=500_000_000))
def test_property_timestamp_roundtrip(ms: int):
    formatted = format_timestamp_ms(ms)
    assert parse_timestamp_ms(formatted, strict=True) == ms


@hyp_settings(max_examples=75, deadline=None)
@given(st.lists(_valid_segment_st, min_size=0, max_size=25))
def test_property_srt_parse_serialize_roundtrip(segments: list[Segment]):
    srt = segments_to_srt(segments)
    parsed = parse_srt(srt, strict=True)
    assert len(parsed) == len(segments)
    for orig, back in zip(segments, parsed, strict=True):
        assert back.start_ms == orig.start_ms
        assert back.end_ms == orig.end_ms
        assert back.text == orig.text


@hyp_settings(max_examples=75, deadline=None)
@given(
    st.lists(_valid_segment_st, min_size=1, max_size=15),
    st.integers(min_value=1, max_value=10),
)
def test_property_rechunk_invariants(segments: list[Segment], wpl: int):
    # Ensure non-overlapping sorted canonical cues for strict boundary verification
    ordered = []
    cursor = 0
    for seg in segments:
        dur = max(1, (seg.end_ms or 1) - (seg.start_ms or 0))
        ordered.append(
            Segment(start=cursor / 1000.0, end=(cursor + dur) / 1000.0, text=seg.text, start_ms=cursor, end_ms=cursor + dur)
        )
        cursor += dur + 2000  # 2s gap between cues

    out = rechunk_by_words(ordered, wpl)
    # 1. Exact word order and word content preserved across the entire transcript.
    orig_words = [w for s in ordered for w in s.text.split()]
    out_words = [w for s in out for w in s.text.split()]
    assert out_words == orig_words

    # 2. Every output cue has strictly positive duration and falls entirely inside ONE canonical cue.
    for sub in out:
        assert sub.start_ms is not None and sub.end_ms is not None
        assert 0 <= sub.start_ms < sub.end_ms
        assert any(c.start_ms <= sub.start_ms and sub.end_ms <= c.end_ms for c in ordered)
        # Word count respects wpl unless cue duration in ms couldn't be subdivided without 0ms cues.
        containing = next(c for c in ordered if c.start_ms <= sub.start_ms and sub.end_ms <= c.end_ms)
        if (containing.end_ms - containing.start_ms) >= (len(containing.text.split()) + wpl - 1) // wpl:
            assert len(sub.text.split()) <= wpl


@hyp_settings(max_examples=75, deadline=None)
@given(
    st.lists(st.integers(min_value=10, max_value=5000), min_size=1, max_size=30),
    st.floats(min_value=-5.0, max_value=200.0, allow_nan=False, allow_infinity=False),
)
def test_property_segment_index_matches_linear_on_non_overlapping(durations: list[int], query: float):
    segs = []
    t = 0
    for i, d in enumerate(durations):
        segs.append(Segment(start=t / 1000.0, end=(t + d) / 1000.0, text=f"c{i}", start_ms=t, end_ms=t + d))
        t += d + 250  # gap

    idx = SegmentIndex(segs)
    expected = -1
    for i, s in enumerate(segs):
        if s.start <= query < s.end:
            expected = i
            break
    assert idx.find_active(query) == expected
