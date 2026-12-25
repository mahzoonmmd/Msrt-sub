"""Tests for resilient HistoryStore loading, per-record recovery, bounded retention, and CRUD."""
from __future__ import annotations

import json
import threading
from pathlib import Path

from app.history import HistoryStore


def test_history_skips_malformed_records_and_preserves_valid_ones(isolated_app_dir: Path):
    hfile = isolated_app_dir / "history.json"
    records = [
        {
            "id": "valid-1",
            "created_at": 1_700_000_100.0,
            "kind": "video",
            "filename": "clip1.mp4",
            "source_lang": "en",
            "words_per_line": 6,
            "original_text": "hello",
            "translated_text": "سلام",
            "srt_source": "1\n00:00:00,000 --> 00:00:01,000\nhello\n",
            "srt_translated": "1\n00:00:00,000 --> 00:00:01,000\nسلام\n",
            "unknown_future_field": 12345,
        },
        "not-a-dict",
        {"id": "bad-kind", "created_at": 100.0, "kind": "audio", "filename": "x.mp3", "source_lang": "en"},
        {"id": "bad-ts", "created_at": "nope", "kind": "video", "filename": "x.mp4", "source_lang": "en"},
        {"id": "valid-1", "created_at": 1_700_000_200.0, "kind": "video", "filename": "dup.mp4", "source_lang": "en"},
        {
            "id": "valid-2",
            "created_at": 1_700_000_300.0,
            "kind": "srt",
            "filename": "subs.srt",
            "source_lang": "fa",
        },
    ]
    hfile.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")

    store = HistoryStore()
    items = store.all()
    assert store.skipped_records == 4
    assert store.load_warning is not None
    # Newest first!
    assert [i.id for i in items] == ["valid-2", "valid-1"]


def test_history_corrupt_json_preserved_until_save_then_quarantined(isolated_app_dir: Path):
    hfile = isolated_app_dir / "history.json"
    hfile.write_text("[{broken", encoding="utf-8")

    store = HistoryStore()
    assert store.all() == []
    assert store.load_warning is not None
    assert hfile.read_text(encoding="utf-8") == "[{broken"

    store.add(kind="video", filename="new.mp4", source_lang="en")
    backups = list(isolated_app_dir.glob("history.json.corrupt.*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "[{broken"
    assert len(HistoryStore().all()) == 1


def test_history_bounded_retention_and_crud_version_bumps(isolated_app_dir: Path):
    store = HistoryStore(max_items=3)
    v0 = store.version
    ids = []
    for i in range(5):
        item = store.add(kind="video", filename=f"v{i}.mp4", source_lang="en")
        ids.append(item.id)
    assert store.version == v0 + 5
    # Retains newest 3 items in descending order.
    assert [i.filename for i in store.all()] == ["v4.mp4", "v3.mp4", "v2.mp4"]

    assert store.update(ids[-1], words_per_line=3, srt_source="updated") is True
    assert store.get(ids[-1]).words_per_line == 3
    assert store.get(ids[-1]).srt_source == "updated"

    assert store.delete(ids[-1]) is True
    assert store.delete("non-existent") is False
    assert [i.filename for i in store.all()] == ["v3.mp4", "v2.mp4"]


def test_history_concurrent_adds_are_thread_safe(isolated_app_dir: Path):
    store = HistoryStore(max_items=100)
    errors: list[Exception] = []

    def adder(tid: int):
        try:
            for j in range(5):
                store.add(kind="video", filename=f"t{tid}_{j}.mp4", source_lang="en")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=adder, args=(k,)) for k in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert not errors
    assert len(store.all()) == 20
    assert len(HistoryStore().all()) == 20
