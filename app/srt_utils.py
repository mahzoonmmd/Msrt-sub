"""
srt_utils.py
------------
Subtitle cue model, high-fidelity SRT parsing and serialization,
boundary-preserving word re-chunking, and indexed active-cue lookup.

Key guarantees:
  - Internal integer-millisecond timing (`start_ms`, `end_ms`) avoids
    cumulative floating-point rounding drift during SRT round-trips and
    translations.
  - Malformed SRT timestamps are never silently converted to `0.0`.
  - Multiline cues, Persian Unicode (including ZWNJ), mixed RTL/LTR,
    formatting tags, long (>100h) timestamps, and optional cue-position
    settings are preserved across parse -> serialize round-trips.
  - `rechunk_by_words` operates within each canonical cue boundary and
    never merges speech across silent gaps or unrelated cues. Note that
    sub-cue timestamps produced by word-count splitting are proportional
    estimates, not true word-level acoustic alignments.
  - `SegmentIndex` provides O(log n) active-cue lookup for sorted
    non-overlapping cues and deterministic latest-started selection for
    overlapping cues.
"""
from __future__ import annotations

import bisect
import math
import re
from dataclasses import dataclass, field
from typing import List, Optional, Sequence, Tuple

_TIMESTAMP_RE = re.compile(
    r"^(?P<h>\d+):(?P<m>\d{2}):(?P<s>\d{2})(?P<sep>[,.])(?P<ms>\d{1,3})$"
)
_TIMING_LINE_RE = re.compile(
    r"^\s*(?P<start>\S+)\s*-->\s*(?P<end>\S+)(?:\s+(?P<settings>.+?))?\s*$"
)
_CUE_INDEX_RE = re.compile(r"^\d+$")
_BLANK_LINE_SPLIT_RE = re.compile(r"\n[ \t]*\n+")
_CRLF_NORMALIZE_RE = re.compile(r"\r+\n")


@dataclass(frozen=True)
class SrtDiagnostic:
    block_index: int
    line_number: int
    code: str
    message: str


class SrtParseError(ValueError):
    """Raised in strict parsing mode or when an SRT file cannot be decoded/parsed."""

    def __init__(self, message: str, diagnostics: Optional[Sequence[SrtDiagnostic]] = None):
        super().__init__(message)
        self.diagnostics: List[SrtDiagnostic] = list(diagnostics or [])


@dataclass
class Segment:
    start: float  # seconds
    end: float    # seconds
    text: str
    start_ms: Optional[int] = None
    end_ms: Optional[int] = None
    index: Optional[int] = None
    settings: str = ""

    def __post_init__(self) -> None:
        if self.start_ms is None:
            self.start_ms = int(round(self.start * 1000.0)) if math.isfinite(self.start) else 0
        else:
            self.start_ms = int(self.start_ms)
            self.start = self.start_ms / 1000.0

        if self.end_ms is None:
            self.end_ms = int(round(self.end * 1000.0)) if math.isfinite(self.end) else 0
        else:
            self.end_ms = int(self.end_ms)
            self.end = self.end_ms / 1000.0

    def resolved_start_ms(self) -> int:
        if self.start_ms is not None and math.isfinite(self.start) and abs(self.start - self.start_ms / 1000.0) < 1e-6:
            return self.start_ms
        return int(round(self.start * 1000.0)) if math.isfinite(self.start) else 0

    def resolved_end_ms(self) -> int:
        if self.end_ms is not None and math.isfinite(self.end) and abs(self.end - self.end_ms / 1000.0) < 1e-6:
            return self.end_ms
        return int(round(self.end * 1000.0)) if math.isfinite(self.end) else 0


@dataclass
class SrtParseResult:
    segments: List[Segment] = field(default_factory=list)
    diagnostics: List[SrtDiagnostic] = field(default_factory=list)
    skipped_blocks: int = 0


def format_timestamp_ms(ms: int) -> str:
    """Format integer milliseconds as `HH:MM:SS,mmm` (supports hours >= 100)."""
    clamped = max(0, int(ms))
    hours, rem = divmod(clamped, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _format_timestamp(seconds: float) -> str:
    if not math.isfinite(seconds) or seconds < 0:
        seconds = 0.0
    return format_timestamp_ms(int(round(seconds * 1000.0)))


def parse_timestamp_ms(ts: str, *, strict: bool = False) -> int:
    """
    Parse an SRT timestamp (`HH:MM:SS,mmm` or `.mmm`) into integer milliseconds.
    Raises `ValueError` on malformed values instead of silently returning 0.
    """
    if not isinstance(ts, str):
        raise ValueError(f"Timestamp must be a string, got {type(ts).__name__}")
    cleaned = ts.strip()
    match = _TIMESTAMP_RE.match(cleaned)
    if not match:
        raise ValueError(f"Malformed SRT timestamp: {ts!r}")

    if strict and (match.group("sep") != "," or len(match.group("ms")) != 3):
        raise ValueError(f"Non-standard SRT timestamp in strict mode: {ts!r}")

    h = int(match.group("h"))
    m = int(match.group("m"))
    s = int(match.group("s"))
    if m >= 60 or s >= 60:
        raise ValueError(f"Out-of-range minutes/seconds in SRT timestamp: {ts!r}")

    # Right-pad fractional milliseconds (",5" -> 500ms, ",25" -> 250ms, ",005" -> 5ms).
    ms_str = match.group("ms").ljust(3, "0")
    ms = int(ms_str)
    return ((h * 3600) + (m * 60) + s) * 1000 + ms


def _parse_timestamp(ts: str) -> float:
    return parse_timestamp_ms(ts) / 1000.0


def decode_srt_bytes(raw: bytes) -> Tuple[str, str]:
    """
    Decode raw SRT file bytes supporting UTF-8 (with or without BOM) and
    UTF-16 (with BOM). Raises `SrtParseError` with an actionable message
    for invalid/binary encodings instead of producing silent mojibake.
    """
    if raw.startswith(b"\xef\xbb\xbf"):
        try:
            return raw.decode("utf-8-sig"), "utf-8-sig"
        except UnicodeDecodeError as exc:
            raise SrtParseError(
                "SRT file has a UTF-8 BOM but contains invalid UTF-8 bytes.\n"
                "فایل SRT دارای بایت‌های نامعتبر UTF-8 است."
            ) from exc

    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return raw.decode("utf-16"), "utf-16"
        except UnicodeDecodeError as exc:
            raise SrtParseError(
                "SRT file has a UTF-16 BOM but could not be decoded.\n"
                "رمزگشایی فایل SRT با فرمت UTF-16 ممکن نشد."
            ) from exc

    if b"\x00" in raw:
        raise SrtParseError(
            "File appears to be binary or an unsupported encoding (contains NUL bytes). "
            "Please save the SRT file as UTF-8.\n"
            "فایل انتخاب‌شده باینری است یا کدگذاری آن پشتیبانی نمی‌شود. لطفاً با فرمت UTF-8 ذخیره کنید."
        )

    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError as exc:
        raise SrtParseError(
            "SRT file is not valid UTF-8. Please re-save it using UTF-8 encoding.\n"
            "کدگذاری فایل SRT معتبر نیست (UTF-8 نیست). لطفاً فایل را با کدگذاری UTF-8 ذخیره کنید."
        ) from exc


def _normalize_cue_text_for_srt(text: str) -> str:
    """Preserve intentional multiline cue breaks while preventing blank lines inside a single cue."""
    normalized = _CRLF_NORMALIZE_RE.sub("\n", text).replace("\r", "\n")
    lines = [line.rstrip() for line in normalized.split("\n")]
    # Drop empty lines that would prematurely terminate an SRT block, preserving non-empty lines.
    non_empty = [line for line in lines if line.strip() != ""]
    return "\n".join(non_empty).strip()


def segments_to_srt(segments: Sequence[Segment], *, preserve_indices: bool = False) -> str:
    """Serialize subtitle segments into standard SubRip (`.srt`) format."""
    if not segments:
        return ""

    blocks: List[str] = []
    for seq_idx, seg in enumerate(segments, start=1):
        cue_num = seg.index if (preserve_indices and seg.index is not None) else seq_idx
        start_ts = format_timestamp_ms(seg.resolved_start_ms())
        end_ts = format_timestamp_ms(seg.resolved_end_ms())
        timing_line = f"{start_ts} --> {end_ts}"
        if seg.settings and seg.settings.strip():
            timing_line = f"{timing_line} {seg.settings.strip()}"
        text = _normalize_cue_text_for_srt(seg.text)
        blocks.append(f"{cue_num}\n{timing_line}\n{text}")
    return "\n\n".join(blocks) + "\n"


def parse_srt_detailed(content: str, *, strict: bool = False) -> SrtParseResult:
    """
    Parse SubRip (`.srt`) text into `Segment` objects with integer-ms timing
    and structured diagnostics.

    - Preserves multiline text, formatting tags, Persian Unicode + ZWNJ,
      original cue indices, cue-position settings, and legitimate overlaps.
    - Never silently turns malformed timestamps into `0.0`.
    - In `strict=True` mode, raises `SrtParseError` on malformed blocks,
      invalid timestamps, reversed intervals, or zero-duration cues.
    - In `strict=False` (tolerant) mode, skips malformed/reversed blocks
      with diagnostics while preserving all valid cues.
    """
    result = SrtParseResult()
    if not content:
        return result

    cleaned = _CRLF_NORMALIZE_RE.sub("\n", content.lstrip("\ufeff")).replace("\r", "\n")
    if not cleaned.strip():
        return result

    # Compute starting line numbers for each block cleanly.
    pos = 0
    block_idx = 0
    seen_indices: set[int] = set()

    for match in re.finditer(r"[^\n]+(?:\n(?![ \t]*\n)[^\n]*)*", cleaned):
        block_text = match.group(0)
        if not block_text.strip():
            continue
        block_idx += 1
        line_no = cleaned.count("\n", pos, match.start()) + 1
        # Advance cumulative line count tracking efficiently.
        pos = match.start()

        raw_lines = block_text.split("\n")
        # Strip leading/trailing completely empty lines within the matched block.
        while raw_lines and raw_lines[0].strip() == "":
            raw_lines.pop(0)
            line_no += 1
        while raw_lines and raw_lines[-1].strip() == "":
            raw_lines.pop()

        if not raw_lines:
            continue

        cue_index: Optional[int] = None
        time_line_idx = 0
        first_stripped = raw_lines[0].strip()
        if _CUE_INDEX_RE.match(first_stripped):
            cue_index = int(first_stripped)
            if cue_index in seen_indices:
                result.diagnostics.append(
                    SrtDiagnostic(
                        block_index=block_idx,
                        line_number=line_no,
                        code="duplicate_index",
                        message=f"Duplicate cue number {cue_index} at line {line_no}.",
                    )
                )
            seen_indices.add(cue_index)
            time_line_idx = 1
        else:
            result.diagnostics.append(
                SrtDiagnostic(
                    block_index=block_idx,
                    line_number=line_no,
                    code="missing_index",
                    message=f"Missing cue number at line {line_no}.",
                )
            )

        if time_line_idx >= len(raw_lines):
            diag = SrtDiagnostic(
                block_index=block_idx,
                line_number=line_no,
                code="missing_timing",
                message=f"Cue block {block_idx} at line {line_no} is missing a timestamp line.",
            )
            result.diagnostics.append(diag)
            result.skipped_blocks += 1
            if strict:
                raise SrtParseError(diag.message, result.diagnostics)
            continue

        time_line = raw_lines[time_line_idx]
        m = _TIMING_LINE_RE.match(time_line)
        if not m:
            diag = SrtDiagnostic(
                block_index=block_idx,
                line_number=line_no + time_line_idx,
                code="missing_separator",
                message=f"Malformed timestamp line at line {line_no + time_line_idx}: expected 'START --> END'.",
            )
            result.diagnostics.append(diag)
            result.skipped_blocks += 1
            if strict:
                raise SrtParseError(diag.message, result.diagnostics)
            continue

        try:
            start_ms = parse_timestamp_ms(m.group("start"), strict=strict)
            end_ms = parse_timestamp_ms(m.group("end"), strict=strict)
        except ValueError as exc:
            diag = SrtDiagnostic(
                block_index=block_idx,
                line_number=line_no + time_line_idx,
                code="invalid_timestamp",
                message=f"Invalid timestamp at line {line_no + time_line_idx}: {exc}",
            )
            result.diagnostics.append(diag)
            result.skipped_blocks += 1
            if strict:
                raise SrtParseError(diag.message, result.diagnostics) from exc
            continue

        if end_ms < start_ms:
            diag = SrtDiagnostic(
                block_index=block_idx,
                line_number=line_no + time_line_idx,
                code="reversed_interval",
                message=f"Reversed cue interval at line {line_no + time_line_idx} ({start_ms}ms > {end_ms}ms).",
            )
            result.diagnostics.append(diag)
            result.skipped_blocks += 1
            if strict:
                raise SrtParseError(diag.message, result.diagnostics)
            continue

        if end_ms == start_ms:
            diag = SrtDiagnostic(
                block_index=block_idx,
                line_number=line_no + time_line_idx,
                code="zero_duration",
                message=f"Zero-duration cue at line {line_no + time_line_idx} ({start_ms}ms).",
            )
            result.diagnostics.append(diag)
            if strict:
                raise SrtParseError(diag.message, result.diagnostics)

        settings = (m.group("settings") or "").strip()
        text_lines = [ln.rstrip() for ln in raw_lines[time_line_idx + 1:]]
        text = "\n".join(text_lines).strip()

        if strict and not text:
            diag = SrtDiagnostic(
                block_index=block_idx,
                line_number=line_no + time_line_idx,
                code="empty_text",
                message=f"Empty cue text at line {line_no + time_line_idx}.",
            )
            result.diagnostics.append(diag)
            raise SrtParseError(diag.message, result.diagnostics)

        result.segments.append(
            Segment(
                start=start_ms / 1000.0,
                end=end_ms / 1000.0,
                text=text,
                start_ms=start_ms,
                end_ms=end_ms,
                index=cue_index,
                settings=settings,
            )
        )

    return result


def parse_srt(content: str, *, strict: bool = False) -> List[Segment]:
    """Parse SRT text into a list of `Segment` objects."""
    return parse_srt_detailed(content, strict=strict).segments


def strip_timestamps(segments: Sequence[Segment]) -> str:
    """Plain running text with no cue numbers or timing — for copy/paste."""
    return "\n".join(seg.text.strip() for seg in segments if seg.text.strip())


def rechunk_by_words(segments: Sequence[Segment], words_per_line: int) -> List[Segment]:
    """
    Split each canonical subtitle cue into sub-cues of at most
    `words_per_line` words without ever crossing cue boundaries or merging
    speech across silent gaps.

    Sub-cue timestamps are proportional estimates interpolated within each
    cue's original `[start, end]` range in integer milliseconds (not true
    word-level acoustic alignment). Always call this on canonical source
    segments rather than previously re-chunked output.
    """
    max_words = max(1, min(10, int(words_per_line)))
    new_segments: List[Segment] = []

    for seg in segments:
        words = seg.text.split()
        if not words:
            continue

        start_ms = max(0, seg.resolved_start_ms())
        end_ms = max(start_ms, seg.resolved_end_ms())
        span_ms = end_ms - start_ms

        if len(words) <= max_words or span_ms <= 0:
            new_segments.append(
                Segment(
                    start=start_ms / 1000.0,
                    end=end_ms / 1000.0,
                    text=" ".join(words),
                    start_ms=start_ms,
                    end_ms=end_ms,
                    settings=seg.settings,
                )
            )
            continue

        chunks = [words[i:i + max_words] for i in range(0, len(words), max_words)]
        num_chunks = len(chunks)

        # If a cue's total duration in milliseconds is shorter than the number
        # of sub-cues, subdividing further would force 0ms sub-cues or exceed
        # the original valid timing range; keep the cue intact instead.
        if span_ms < num_chunks:
            new_segments.append(
                Segment(
                    start=start_ms / 1000.0,
                    end=end_ms / 1000.0,
                    text=" ".join(words),
                    start_ms=start_ms,
                    end_ms=end_ms,
                    settings=seg.settings,
                )
            )
            continue

        total_words = len(words)
        words_seen = 0
        prev_end_ms = start_ms

        for idx, chunk_words in enumerate(chunks):
            words_seen += len(chunk_words)
            sub_start_ms = prev_end_ms
            remaining_chunks = num_chunks - idx - 1

            if remaining_chunks == 0:
                sub_end_ms = end_ms
            else:
                proportional_end = start_ms + (span_ms * words_seen) // total_words
                # Guarantee >=1ms per sub-cue and leave >=1ms for every remaining sub-cue.
                min_end = sub_start_ms + 1
                max_end = end_ms - remaining_chunks
                sub_end_ms = max(min_end, min(max_end, proportional_end))

            new_segments.append(
                Segment(
                    start=sub_start_ms / 1000.0,
                    end=sub_end_ms / 1000.0,
                    text=" ".join(chunk_words),
                    start_ms=sub_start_ms,
                    end_ms=sub_end_ms,
                    settings=seg.settings,
                )
            )
            prev_end_ms = sub_end_ms

    return new_segments


class SegmentIndex:
    """
    Precomputed timeline index for fast active-cue lookup during playback.

    - Sorted non-overlapping cues: O(log n) binary search.
    - Sorted overlapping cues: O(log n + k) lookup using prefix max-end;
      when multiple cues overlap at time `t`, selects the most recently
      started active cue so playback highlighting advances naturally.
    - Unsorted input: falls back cleanly without breaking correctness.
    """

    def __init__(self, segments: Sequence[Segment]) -> None:
        self._count = len(segments)
        self._starts: List[float] = []
        self._ends: List[float] = []
        self._prefix_max_end: List[float] = []
        self._is_sorted = True
        self._has_overlaps = False

        prev_start = -math.inf
        max_end = -math.inf
        for seg in segments:
            s = seg.start
            e = seg.end
            if s < prev_start:
                self._is_sorted = False
            if s < max_end:
                self._has_overlaps = True
            if e > max_end:
                max_end = e
            self._starts.append(s)
            self._ends.append(e)
            self._prefix_max_end.append(max_end)
            prev_start = s

    def __len__(self) -> int:
        return self._count

    def find_active(self, t: float) -> int:
        if self._count == 0 or not math.isfinite(t):
            return -1

        if not self._is_sorted:
            # Linear fallback for unsorted lists; pick latest-started active cue.
            best_idx = -1
            best_start = -math.inf
            for i in range(self._count):
                s = self._starts[i]
                if s <= t < self._ends[i] and s >= best_start:
                    best_idx = i
                    best_start = s
            return best_idx

        right = bisect.bisect_right(self._starts, t) - 1
        if right < 0:
            return -1

        if not self._has_overlaps:
            return right if t < self._ends[right] else -1

        if self._prefix_max_end[right] <= t:
            return -1

        idx = right
        while idx >= 0 and self._prefix_max_end[idx] > t:
            if self._starts[idx] <= t < self._ends[idx]:
                return idx
            idx -= 1
        return -1


def find_active_segment_index(segments: Sequence[Segment], t: float) -> int:
    """
    Return the index of the segment spoken at time `t` (seconds), or -1
    if `t` falls in a silent gap before/between/after cues.

    For repeated playback lookups on a stable cue list, prefer building a
    `SegmentIndex` once and calling `index.find_active(t)` in O(log n).
    """
    if not segments or not math.isfinite(t):
        return -1
    return SegmentIndex(segments).find_active(t)
