"""Tests for thread-safe UsageTracker, injectable clock resets, validation, and atomic persistence."""
from __future__ import annotations

import threading
from pathlib import Path

import pytest

from app.config import USAGE_WINDOW_SECONDS, UsageTracker


def test_usage_tracker_concurrent_adds_and_refreshes_lose_zero_increments(isolated_app_dir: Path):
    tracker = UsageTracker()
    errors: list[Exception] = []

    def worker_add():
        try:
            for _ in range(25):
                tracker.add(10)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def worker_refresh():
        try:
            for _ in range(25):
                tracker.refresh()
                _ = tracker.snapshot()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker_add) for _ in range(6)]
    threads += [threading.Thread(target=worker_refresh) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert not errors
    assert tracker.tokens_used == 6 * 25 * 10

    # Reload fresh tracker from disk -> must match persisted total.
    reloaded = UsageTracker()
    assert reloaded.tokens_used == 6 * 25 * 10


def test_usage_tracker_deterministic_24h_rolling_reset(isolated_app_dir: Path):
    now = [1_700_000_000.0]
    tracker = UsageTracker(clock=lambda: now[0])
    tracker.add(5000)
    assert tracker.tokens_used == 5000
    assert tracker.seconds_until_reset == USAGE_WINDOW_SECONDS

    # Advance 12 hours -> still active.
    now[0] += 12 * 3600
    assert tracker.tokens_used == 5000
    assert tracker.seconds_until_reset == 12 * 3600

    # Advance past 24 hours -> automatic reset to 0.
    now[0] += 12 * 3600 + 5
    assert tracker.tokens_used == 0
    assert tracker.seconds_until_reset == USAGE_WINDOW_SECONDS


def test_usage_tracker_explicit_reset(isolated_app_dir: Path):
    now = [1_700_000_000.0]
    tracker = UsageTracker(clock=lambda: now[0])
    tracker.add(1234)
    assert tracker.tokens_used == 1234
    now[0] += 3600
    tracker.reset()
    assert tracker.tokens_used == 0
    assert tracker.seconds_until_reset == USAGE_WINDOW_SECONDS


@pytest.mark.parametrize("bad_val", [-1, -500, True, False, float("nan"), float("inf"), "100", None])
def test_usage_tracker_rejects_invalid_token_counts(isolated_app_dir: Path, bad_val):
    tracker = UsageTracker()
    with pytest.raises(ValueError):
        tracker.add(bad_val)  # type: ignore[arg-type]
    assert tracker.tokens_used == 0


def test_usage_tracker_quarantines_corrupt_file_on_next_save(isolated_app_dir: Path):
    usage_file = isolated_app_dir / "usage.json"
    usage_file.write_text("{corrupt", encoding="utf-8")

    tracker = UsageTracker()
    assert tracker.load_warning is not None
    # Corrupt file untouched until next save.
    assert usage_file.read_text(encoding="utf-8") == "{corrupt"

    tracker.add(42)
    assert tracker.tokens_used == 42
    backups = list(isolated_app_dir.glob("usage.json.corrupt.*"))
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "{corrupt"
