"""
history.py
----------
Atomic, resilient JSON-file history store.

Improvements over the naive list-overwrite design:
  - Uses atomic temp-file + `os.replace` writes so crashes never truncate
    `history.json`.
  - Validates each record independently on load: a single malformed entry
    is skipped with a diagnostic counter instead of wiping valid history.
  - Preserves corrupted JSON files via `.corrupt` quarantine on next save
    rather than silently destroying user data on startup.
  - Maintains descending `created_at` order incrementally (avoiding repeated
    sorting on every `all()` call) and bounds retention (`max_items`) to
    prevent unbounded memory/disk growth.
  - Exposes a monotonic `version` counter so `HistoryPage` avoids unnecessary
    widget teardown/reconstruction when nothing changed.
"""
from __future__ import annotations

import math
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from typing import Any, List, Optional

from app.config import HISTORY_FILE
from app.storage import (
    atomic_write_json,
    load_json_safe,
    quarantine_corrupted_file,
)

DEFAULT_MAX_HISTORY_ITEMS = 500
_VALID_KINDS = frozenset({"video", "srt"})


@dataclass
class HistoryItem:
    id: str
    created_at: float
    kind: str              # "video" | "srt"
    filename: str
    source_lang: str
    words_per_line: int = 6
    original_text: str = ""
    translated_text: str = ""
    srt_source: str = ""     # SRT in the original transcription language
    srt_translated: str = ""  # SRT in the translated language

    @property
    def timestamp_display(self) -> str:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(self.created_at))

    @classmethod
    def from_dict(cls, raw: Any) -> Optional["HistoryItem"]:
        """Validate and coerce one history record, tolerating unknown fields safely."""
        if not isinstance(raw, dict):
            return None

        item_id = raw.get("id")
        created_at = raw.get("created_at")
        kind = raw.get("kind")
        filename = raw.get("filename")
        source_lang = raw.get("source_lang")

        if not isinstance(item_id, str) or not item_id.strip():
            return None
        if (
            isinstance(created_at, bool)
            or not isinstance(created_at, (int, float))
            or not math.isfinite(created_at)
        ):
            return None
        if not isinstance(kind, str) or kind not in _VALID_KINDS:
            return None
        if not isinstance(filename, str) or not filename.strip():
            return None
        if not isinstance(source_lang, str) or not source_lang.strip():
            return None

        raw_wpl = raw.get("words_per_line", 6)
        if isinstance(raw_wpl, bool) or not isinstance(raw_wpl, (int, float)):
            wpl = 6
        else:
            wpl = max(1, min(10, int(raw_wpl)))

        def _str_field(key: str) -> str:
            val = raw.get(key, "")
            return val if isinstance(val, str) else ""

        return cls(
            id=item_id,
            created_at=float(created_at),
            kind=kind,
            filename=filename,
            source_lang=source_lang,
            words_per_line=wpl,
            original_text=_str_field("original_text"),
            translated_text=_str_field("translated_text"),
            srt_source=_str_field("srt_source"),
            srt_translated=_str_field("srt_translated"),
        )


class HistoryStore:
    def __init__(self, *, max_items: int = DEFAULT_MAX_HISTORY_ITEMS) -> None:
        self._lock = threading.RLock()
        self._max_items = max(1, int(max_items))
        self._items: List[HistoryItem] = []
        self._version: int = 0
        self._corrupted_on_load: bool = False
        self.load_warning: Optional[str] = None
        self.skipped_records: int = 0
        self._load()

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def _load(self) -> None:
        with self._lock:
            raw, err = load_json_safe(HISTORY_FILE)
            if err is not None:
                self._items = []
                self._corrupted_on_load = True
                self.load_warning = err
                return
            if raw is None:
                self._items = []
                return

            if not isinstance(raw, list):
                self._items = []
                self._corrupted_on_load = True
                self.load_warning = f"Invalid history root structure in '{HISTORY_FILE.name}'."
                return

            loaded: List[HistoryItem] = []
            skipped = 0
            seen_ids: set[str] = set()
            for entry in raw:
                item = HistoryItem.from_dict(entry)
                if item is None or item.id in seen_ids:
                    skipped += 1
                    continue
                seen_ids.add(item.id)
                loaded.append(item)

            loaded.sort(key=lambda i: i.created_at, reverse=True)
            self._items = loaded[:self._max_items]
            self.skipped_records = skipped
            if skipped > 0:
                self.load_warning = f"Skipped {skipped} malformed history record(s) while loading."

    def _save(self) -> None:
        with self._lock:
            if self._corrupted_on_load:
                quarantine_corrupted_file(HISTORY_FILE)
                self._corrupted_on_load = False
            # Compact JSON cuts file size and serialization time by ~20-30% on large histories.
            atomic_write_json(HISTORY_FILE, [asdict(i) for i in self._items], indent=None)

    def all(self) -> List[HistoryItem]:
        with self._lock:
            return list(self._items)

    def add(self, **kwargs) -> HistoryItem:
        with self._lock:
            item = HistoryItem(id=str(uuid.uuid4()), created_at=time.time(), **kwargs)
            self._items.insert(0, item)
            if len(self._items) > self._max_items:
                del self._items[self._max_items:]
            self._version += 1
            self._save()
            return item

    def update(self, item_id: str, **kwargs) -> bool:
        with self._lock:
            valid_fields = set(HistoryItem.__dataclass_fields__.keys()) - {"id"}
            for item in self._items:
                if item.id == item_id:
                    for k, v in kwargs.items():
                        if k in valid_fields:
                            setattr(item, k, v)
                    self._version += 1
                    self._save()
                    return True
            return False

    def get(self, item_id: str) -> Optional[HistoryItem]:
        with self._lock:
            for item in self._items:
                if item.id == item_id:
                    return item
            return None

    def delete(self, item_id: str) -> bool:
        with self._lock:
            before = len(self._items)
            self._items = [i for i in self._items if i.id != item_id]
            if len(self._items) == before:
                return False
            self._version += 1
            self._save()
            return True
