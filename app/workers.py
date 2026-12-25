"""
workers.py
----------
QThread workers with explicit job identity, immutable startup configuration,
cooperative cancellation (`threading.Event`), session cleanup, and safe
progress/retry reporting.

VideoPipelineWorker: video -> single-pass ffmpeg audio chunks -> Gemini
                     (transcribe + translate per chunk) -> validated SRTs
SrtTranslateWorker:  existing .srt file/text -> decoded & parsed off-GUI ->
                     Gemini translation (timing preserved) -> SRT
"""
from __future__ import annotations

import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Callable, List, Optional

from PyQt6.QtCore import QThread, pyqtSignal

from app.ffmpeg_utils import (
    AudioChunk,
    FfmpegNotFoundError,
    MediaValidationError,
    ProcessCancelledError,
    extract_and_split_audio,
)
from app.gemini_client import (
    GeminiCancelledError,
    GeminiClient,
    GeminiError,
)
from app.logging_config import get_logger
from app.srt_utils import (
    Segment,
    SrtParseError,
    decode_srt_bytes,
    parse_srt_detailed,
    rechunk_by_words,
    segments_to_srt,
)


class JobState(str, Enum):
    IDLE = "idle"
    PREPARING = "preparing"
    RUNNING = "running"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True)
class VideoJobConfig:
    video_path: str
    source_lang: str
    target_lang: str
    words_per_line: int
    filename: str
    job_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


@dataclass(frozen=True)
class SrtJobConfig:
    source_lang: str
    target_lang: str
    filename: str
    srt_path: Optional[str] = None
    srt_text: Optional[str] = None
    job_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])


class VideoPipelineWorker(QThread):
    progress = pyqtSignal(str)           # i18n key describing current step
    progress_detail = pyqtSignal(str, dict)  # (i18n_key, format_params)
    finished_ok = pyqtSignal(dict)       # includes job_id, captured config, segments, SRTs
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(
        self,
        api_key: str,
        video_path: str,
        source_lang: str,
        words_per_line: int,
        on_tokens: Optional[Callable[[int], None]] = None,
        job_id: Optional[str] = None,
    ):
        super().__init__()
        self.api_key = api_key
        self.video_path = video_path
        self.source_lang = source_lang
        self.target_lang = "fa" if source_lang == "en" else "en"
        self.words_per_line = max(1, min(10, int(words_per_line)))
        self.on_tokens = on_tokens
        self.config = VideoJobConfig(
            video_path=video_path,
            source_lang=source_lang,
            target_lang=self.target_lang,
            words_per_line=self.words_per_line,
            filename=Path(video_path).name if video_path else "video",
            job_id=job_id or uuid.uuid4().hex[:12],
        )
        self.job_id = self.config.job_id
        self._cancel_event = threading.Event()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def cancel(self) -> None:
        """Thread-safe cooperative cancel: aborts FFmpeg subprocesses, stops
        retry backoff, and prevents further API requests."""
        self._cancel_event.set()

    def _emit_step(self, key: str, **params) -> None:
        if not self._cancel_event.is_set():
            self.progress.emit(key)
            self.progress_detail.emit(key, params)

    def run(self) -> None:
        log = get_logger("msrt.worker.video", job_id=self.job_id)
        log.info(
            "Starting video job (source_lang=%s, target_lang=%s, wpl=%d).",
            self.config.source_lang,
            self.config.target_lang,
            self.config.words_per_line,
        )
        try:
            if self._cancel_event.is_set():
                log.info("Video job cancelled before start.")
                self.cancelled.emit()
                return

            def _on_retry(attempt: int, max_attempts: int, wait_s: float, reason: str) -> None:
                log.warning("API retry %d/%d in %.1fs (reason=%s).", attempt, max_attempts, wait_s, reason)
                self._emit_step(
                    "process.step_retrying",
                    attempt=attempt,
                    total=max_attempts,
                    wait=max(1, int(round(wait_s))),
                )

            with GeminiClient(
                self.api_key,
                on_tokens=self.on_tokens,
                cancel_event=self._cancel_event,
                on_retry=_on_retry,
            ) as client:
                with tempfile.TemporaryDirectory(prefix="msrt_") as tmp:
                    tmp_dir = Path(tmp)

                    self._emit_step("process.step_audio")
                    chunks: List[AudioChunk] = extract_and_split_audio(
                        self.config.video_path,
                        tmp_dir,
                        cancel_event=self._cancel_event,
                    )
                    if self._cancel_event.is_set():
                        log.info("Video job cancelled after audio extraction.")
                        self.cancelled.emit()
                        return

                    media_end = chunks[-1].end_seconds if chunks else None
                    total_chunks = len(chunks)
                    log.info("Audio segmented into %d chunk(s) (media_end=%.2fs).", total_chunks, media_end or 0.0)

                    all_src: List[Segment] = []
                    all_translated: List[Segment] = []
                    for idx, chunk in enumerate(chunks, start=1):
                        if self._cancel_event.is_set():
                            self.cancelled.emit()
                            return
                        if total_chunks > 1:
                            self._emit_step(
                                "process.step_transcribe_chunk",
                                current=idx,
                                total=total_chunks,
                            )
                        else:
                            self._emit_step("process.step_transcribe")

                        src_segs, tr_segs = client.transcribe_translate_chunk(
                            chunk.path,
                            self.config.source_lang,
                            self.config.target_lang,
                            time_offset=chunk.start_seconds,
                            chunk_duration=chunk.duration_seconds,
                            media_end=media_end,
                        )
                        if self._cancel_event.is_set():
                            self.cancelled.emit()
                            return
                        all_src.extend(src_segs)
                        all_translated.extend(tr_segs)

                    if self._cancel_event.is_set():
                        self.cancelled.emit()
                        return
                    if not all_src:
                        raise GeminiError(
                            "No speech detected in this video.\n"
                            "هیچ گفتاری در این ویدیو تشخیص داده نشد."
                        )

                    self._emit_step("process.step_build_srt")
                    src_flowed = rechunk_by_words(all_src, self.config.words_per_line)
                    tr_flowed = rechunk_by_words(all_translated, self.config.words_per_line)

                    result = {
                        "job_id": self.config.job_id,
                        "filename": self.config.filename,
                        "video_path": self.config.video_path,
                        "source_lang": self.config.source_lang,
                        "target_lang": self.config.target_lang,
                        "words_per_line": self.config.words_per_line,
                        "segments_src": all_src,
                        "segments_translated": all_translated,
                        "flowed_src": src_flowed,
                        "flowed_translated": tr_flowed,
                        "srt_src": segments_to_srt(src_flowed),
                        "srt_translated": segments_to_srt(tr_flowed),
                    }
                    if self._cancel_event.is_set():
                        log.info("Video job cancelled before completion.")
                        self.cancelled.emit()
                        return
                    log.info("Video job completed cleanly (%d canonical cues).", len(all_src))
                    self.finished_ok.emit(result)

        except (ProcessCancelledError, GeminiCancelledError):
            log.info("Video job cancelled cleanly.")
            self.cancelled.emit()
        except (FfmpegNotFoundError, MediaValidationError, GeminiError, TimeoutError) as exc:
            if self._cancel_event.is_set():
                log.info("Video job cancelled during error handling.")
                self.cancelled.emit()
            else:
                log.error("Video job failed (%s): %s", exc.__class__.__name__, exc)
                self.failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001
            if self._cancel_event.is_set():
                log.info("Video job cancelled during unexpected error.")
                self.cancelled.emit()
            else:
                log.exception("Unexpected failure in video job.")
                self.failed.emit(str(exc))


class RechunkWorker:
    """Synchronous CPU-light helper that re-flows canonical segments once."""

    @staticmethod
    def rebuild_detailed(
        segments_src: List[Segment],
        segments_translated: List[Segment],
        words_per_line: int,
    ) -> tuple[List[Segment], List[Segment], str, str]:
        src_flowed = rechunk_by_words(segments_src, words_per_line)
        tr_flowed = rechunk_by_words(segments_translated, words_per_line)
        return src_flowed, tr_flowed, segments_to_srt(src_flowed), segments_to_srt(tr_flowed)

    @staticmethod
    def rebuild(segments_src: List[Segment], segments_translated: List[Segment], words_per_line: int):
        _, _, srt_src, srt_tr = RechunkWorker.rebuild_detailed(
            segments_src, segments_translated, words_per_line
        )
        return srt_src, srt_tr


class SrtTranslateWorker(QThread):
    progress = pyqtSignal(str)
    progress_detail = pyqtSignal(str, dict)
    finished_ok = pyqtSignal(str)        # backward-compatible translated SRT text
    finished_result = pyqtSignal(dict)   # full job-correlated payload with captured config
    failed = pyqtSignal(str)
    cancelled = pyqtSignal()

    def __init__(
        self,
        api_key: str,
        srt_text: Optional[str] = None,
        source_lang: str = "en",
        target_lang: str = "fa",
        on_tokens: Optional[Callable[[int], None]] = None,
        *,
        srt_path: Optional[str] = None,
        filename: Optional[str] = None,
        job_id: Optional[str] = None,
    ):
        super().__init__()
        self.api_key = api_key
        self.srt_text = srt_text
        self.srt_path = srt_path
        self.source_lang = source_lang
        self.target_lang = target_lang
        self.on_tokens = on_tokens
        resolved_name = filename or (Path(srt_path).name if srt_path else "subtitles.srt")
        self.config = SrtJobConfig(
            source_lang=source_lang,
            target_lang=target_lang,
            filename=resolved_name,
            srt_path=srt_path,
            srt_text=srt_text,
            job_id=job_id or uuid.uuid4().hex[:12],
        )
        self.job_id = self.config.job_id
        self._cancel_event = threading.Event()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def cancel(self) -> None:
        self._cancel_event.set()

    def _emit_step(self, key: str, **params) -> None:
        if not self._cancel_event.is_set():
            self.progress.emit(key)
            self.progress_detail.emit(key, params)

    def _load_srt_text(self) -> str:
        if self.config.srt_text is not None:
            return self.config.srt_text
        if not self.config.srt_path:
            raise SrtParseError("No SRT file or content was provided.")
        path = Path(self.config.srt_path)
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise SrtParseError(
                f"Could not read SRT file: {exc}\n"
                "خواندن فایل SRT ممکن نشد."
            ) from exc
        text, _encoding = decode_srt_bytes(raw)
        return text

    def run(self) -> None:
        log = get_logger("msrt.worker.srt", job_id=self.job_id)
        log.info(
            "Starting SRT translation job (source_lang=%s, target_lang=%s).",
            self.config.source_lang,
            self.config.target_lang,
        )
        try:
            if self._cancel_event.is_set():
                log.info("SRT job cancelled before start.")
                self.cancelled.emit()
                return

            self._emit_step("process.step_parse_srt")
            srt_content = self._load_srt_text()
            if self._cancel_event.is_set():
                self.cancelled.emit()
                return

            parsed = parse_srt_detailed(srt_content, strict=False)
            segments = parsed.segments
            if not segments or not any(s.text.strip() for s in segments):
                raise GeminiError(
                    "Could not parse any valid subtitle text from this SRT file.\n"
                    "هیچ متن زیرنویس معتبری در این فایل SRT پیدا نشد."
                )
            log.info("Parsed %d SRT cue(s) (skipped=%d).", len(segments), parsed.skipped_blocks)

            def _on_retry(attempt: int, max_attempts: int, wait_s: float, reason: str) -> None:
                log.warning("API retry %d/%d in %.1fs (reason=%s).", attempt, max_attempts, wait_s, reason)
                self._emit_step(
                    "process.step_retrying",
                    attempt=attempt,
                    total=max_attempts,
                    wait=max(1, int(round(wait_s))),
                )

            self._emit_step("process.step_translate")
            with GeminiClient(
                self.api_key,
                on_tokens=self.on_tokens,
                cancel_event=self._cancel_event,
                on_retry=_on_retry,
            ) as client:
                translated = client.translate_segments(
                    segments, self.config.source_lang, self.config.target_lang
                )

            if self._cancel_event.is_set():
                self.cancelled.emit()
                return

            translated_srt = segments_to_srt(translated)
            original_srt = segments_to_srt(segments)
            payload = {
                "job_id": self.config.job_id,
                "filename": self.config.filename,
                "source_lang": self.config.source_lang,
                "target_lang": self.config.target_lang,
                "srt_source": original_srt,
                "srt_translated": translated_srt,
                "original_text": "\n".join(s.text for s in segments if s.text.strip()),
                "translated_text": "\n".join(s.text for s in translated if s.text.strip()),
                "skipped_blocks": parsed.skipped_blocks,
            }
            log.info("SRT translation job completed cleanly (%d cues).", len(translated))
            self.finished_ok.emit(translated_srt)
            self.finished_result.emit(payload)

        except GeminiCancelledError:
            log.info("SRT translation job cancelled cleanly.")
            self.cancelled.emit()
        except (SrtParseError, GeminiError) as exc:
            if self._cancel_event.is_set():
                log.info("SRT job cancelled during error handling.")
                self.cancelled.emit()
            else:
                log.error("SRT translation job failed (%s): %s", exc.__class__.__name__, exc)
                self.failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001
            if self._cancel_event.is_set():
                log.info("SRT job cancelled during unexpected error.")
                self.cancelled.emit()
            else:
                log.exception("Unexpected failure in SRT translation job.")
                self.failed.emit(str(exc))
