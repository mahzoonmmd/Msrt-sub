"""
validation.py
-------------
Centralized validation for untrusted AI-generated transcription segments
and timestamps.

Imported user SRT files have different tolerance requirements (handled in
`app.srt_utils`) than model-generated transcription output, where malformed
or severely out-of-bounds timestamps must be detected and rejected rather
than silently clamped into plausible-looking subtitles.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, List, Optional, Tuple

from app.srt_utils import Segment

# Small rounding tolerance (seconds) allowed when an AI timestamp slightly
# overshoots the end of a chunk due to codec frame granularity or decimal
# rounding. Overshoots beyond this threshold are rejected as malformed.
CHUNK_END_TOLERANCE_SECONDS = 0.5

# If more than half of non-empty model items in a chunk fail validation,
# treat the entire chunk response as malformed rather than silently
# dropping most of the dialogue.
MAX_REJECTION_RATIO = 0.5


class SegmentValidationError(ValueError):
    """Raised when AI-generated segments fail structural or timeline validation."""


@dataclass
class ValidationReport:
    total_raw: int = 0
    accepted_count: int = 0
    repaired_count: int = 0
    rejected_count: int = 0
    deduplicated_count: int = 0
    warnings: List[str] = field(default_factory=list)


def _is_valid_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _to_ms(seconds: float) -> int:
    return int(round(seconds * 1000.0))


def _from_ms(ms: int) -> float:
    return ms / 1000.0


def validate_transcription_items(
    raw_items: Any,
    *,
    chunk_start_seconds: float = 0.0,
    chunk_duration_seconds: Optional[float] = None,
    media_end_seconds: Optional[float] = None,
    end_tolerance: float = CHUNK_END_TOLERANCE_SECONDS,
) -> Tuple[List[Segment], List[Segment], ValidationReport]:
    """
    Validate raw Gemini transcription+translation items in chunk-relative
    coordinates, then shift valid cues onto the absolute media timeline
    using `chunk_start_seconds` exactly once.

    Policy:
      - `raw_items` must be a list. An empty list is valid (silent chunk).
      - Each item must be a dict with finite numeric (non-bool) `start`
        and `end`, and non-empty string `original` and `translated`.
      - `start >= 0.0` and `end > start` strictly (negative, zero-length,
        and reversed intervals are rejected).
      - When `chunk_duration_seconds` is provided:
          * Minor end overshoot (`chunk_duration < end <= chunk_duration + end_tolerance`
            with `start < chunk_duration`) is clamped to `chunk_duration`.
          * Severe overshoot (`end > chunk_duration + end_tolerance` or
            `start >= chunk_duration`) is rejected.
      - Exact duplicate cues `(abs_start_ms, abs_end_ms, original, translated)`
        are deduplicated.
      - Legitimate overlapping cues are preserved; output is stably sorted
        by `(start, end)`.
      - Source and translated lists always have identical length and
        matching timestamps per cue.
    """
    if not isinstance(raw_items, list):
        raise SegmentValidationError("Model response must be a JSON array of subtitle cues.")

    if not _is_valid_number(chunk_start_seconds) or chunk_start_seconds < 0.0:
        raise ValueError(f"Invalid chunk_start_seconds: {chunk_start_seconds!r}")
    if chunk_duration_seconds is not None and (
        not _is_valid_number(chunk_duration_seconds) or chunk_duration_seconds <= 0.0
    ):
        raise ValueError(f"Invalid chunk_duration_seconds: {chunk_duration_seconds!r}")
    if media_end_seconds is not None and (
        not _is_valid_number(media_end_seconds) or media_end_seconds <= 0.0
    ):
        raise ValueError(f"Invalid media_end_seconds: {media_end_seconds!r}")

    report = ValidationReport(total_raw=len(raw_items))
    if not raw_items:
        return [], [], report

    chunk_start_ms = _to_ms(chunk_start_seconds)
    chunk_dur_ms = _to_ms(chunk_duration_seconds) if chunk_duration_seconds is not None else None
    tol_ms = _to_ms(max(0.0, end_tolerance))
    media_end_ms = _to_ms(media_end_seconds) if media_end_seconds is not None else None

    seen_keys: set[Tuple[int, int, str, str]] = set()
    accepted: List[Tuple[int, int, int, str, str]] = []  # (abs_start_ms, abs_end_ms, orig_idx, orig, tr)

    for idx, entry in enumerate(raw_items):
        if not isinstance(entry, dict):
            report.rejected_count += 1
            continue

        raw_start = entry.get("start")
        raw_end = entry.get("end")
        raw_orig = entry.get("original")
        raw_tr = entry.get("translated")

        if not _is_valid_number(raw_start) or not _is_valid_number(raw_end):
            report.rejected_count += 1
            continue

        if not isinstance(raw_orig, str) or not isinstance(raw_tr, str):
            report.rejected_count += 1
            continue

        orig_text = raw_orig.strip()
        tr_text = raw_tr.strip()
        if not orig_text or not tr_text:
            report.rejected_count += 1
            continue

        rel_start = float(raw_start)
        rel_end = float(raw_end)
        if rel_start < 0.0 or rel_end <= rel_start:
            report.rejected_count += 1
            continue

        rel_start_ms = _to_ms(rel_start)
        rel_end_ms = _to_ms(rel_end)
        if rel_end_ms <= rel_start_ms:
            report.rejected_count += 1
            continue

        repaired = False
        if chunk_dur_ms is not None:
            if rel_start_ms >= chunk_dur_ms or rel_end_ms > chunk_dur_ms + tol_ms:
                report.rejected_count += 1
                continue
            if rel_end_ms > chunk_dur_ms:
                rel_end_ms = chunk_dur_ms
                if rel_end_ms <= rel_start_ms:
                    report.rejected_count += 1
                    continue
                repaired = True

        # Apply authoritative chunk offset exactly once in integer milliseconds.
        abs_start_ms = chunk_start_ms + rel_start_ms
        abs_end_ms = chunk_start_ms + rel_end_ms

        if media_end_ms is not None:
            if abs_start_ms >= media_end_ms or abs_end_ms > media_end_ms + tol_ms:
                report.rejected_count += 1
                continue
            if abs_end_ms > media_end_ms:
                abs_end_ms = media_end_ms
                if abs_end_ms <= abs_start_ms:
                    report.rejected_count += 1
                    continue
                repaired = True

        if repaired:
            report.repaired_count += 1

        dedup_key = (abs_start_ms, abs_end_ms, orig_text, tr_text)
        if dedup_key in seen_keys:
            report.deduplicated_count += 1
            continue
        seen_keys.add(dedup_key)
        accepted.append((abs_start_ms, abs_end_ms, idx, orig_text, tr_text))

    report.accepted_count = len(accepted)

    if report.rejected_count > 0:
        ratio = report.rejected_count / report.total_raw
        if report.accepted_count == 0 or ratio > MAX_REJECTION_RATIO:
            raise SegmentValidationError(
                f"Model returned malformed subtitle timestamps/cues "
                f"({report.rejected_count}/{report.total_raw} rejected)."
            )
        report.warnings.append(
            f"Rejected {report.rejected_count} malformed cue(s) out of {report.total_raw}."
        )

    if report.repaired_count > 0:
        report.warnings.append(
            f"Clamped {report.repaired_count} cue end timestamp(s) within {end_tolerance:.2f}s chunk boundary tolerance."
        )

    # Sort stably by (start, end), keeping original index as tie-breaker and
    # preserving legitimate overlapping cues.
    accepted.sort(key=lambda item: (item[0], item[1], item[2]))

    orig_segments = [
        Segment(start=_from_ms(s_ms), end=_from_ms(e_ms), text=orig)
        for s_ms, e_ms, _, orig, _ in accepted
    ]
    tr_segments = [
        Segment(start=_from_ms(s_ms), end=_from_ms(e_ms), text=tr)
        for s_ms, e_ms, _, _, tr in accepted
    ]
    return orig_segments, tr_segments, report
