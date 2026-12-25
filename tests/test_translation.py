"""Regression and completeness tests for SRT cue translation (F-002)."""
from __future__ import annotations

import json
import threading
from unittest.mock import MagicMock

import pytest
import requests

from app.gemini_client import (
    GeminiCancelledError,
    GeminiClient,
    GeminiIncompleteTranslationError,
    RetryPolicy,
)
from app.srt_utils import Segment


def _make_resp(items, finish_reason="STOP", total_tokens=100):
    resp = MagicMock(spec=requests.Response)
    resp.status_code = 200
    resp.headers = {}
    payload = {
        "candidates": [{
            "finishReason": finish_reason,
            "content": {"parts": [{"text": json.dumps(items, ensure_ascii=False)}]},
        }],
        "usageMetadata": {"totalTokenCount": total_tokens},
    }
    resp.json.return_value = payload
    resp.text = json.dumps(payload)
    return resp


def test_missing_translation_id_triggers_targeted_retry_only_for_missing_cue():
    """P0 regression test (F-002): missing cue 1 is retried alone without re-translating cues 0 and 2."""
    segs = [
        Segment(0.0, 2.0, "Hello"),
        Segment(2.0, 4.0, "World"),
        Segment(4.0, 6.0, "Goodbye"),
    ]
    seen_requests: list[list[dict]] = []

    def fake_post(url, headers=None, json=None, timeout=None, verify=True):
        import json as _j

        req_items = _j.loads(json["contents"][0]["parts"][0]["text"])
        seen_requests.append(req_items)
        if len(seen_requests) == 1:
            # Omit index 1
            return _make_resp([{"i": 0, "text": "سلام"}, {"i": 2, "text": "خداحافظ"}])
        # Second call MUST request ONLY missing index 1
        assert [it["i"] for it in req_items] == [1]
        return _make_resp([{"i": 1, "text": "دنیا"}])

    client = GeminiClient("test-key")
    client._session.post = fake_post
    result = client.translate_segments(segs, "en", "fa")

    assert len(seen_requests) == 2
    assert [s.text for s in result] == ["سلام", "دنیا", "خداحافظ"]
    # Original timestamps preserved strictly.
    assert [(s.start, s.end) for s in result] == [(s.start, s.end) for s in segs]


def test_exhausted_retry_budget_raises_incomplete_never_returns_source_text():
    """F-002: if cue 1 is persistently omitted, must raise GeminiIncompleteTranslationError, never fall back."""
    segs = [
        Segment(0.0, 2.0, "Hello"),
        Segment(2.0, 4.0, "World"),
        Segment(4.0, 6.0, "Goodbye"),
    ]
    client = GeminiClient("test-key", retry_policy=RetryPolicy(max_translation_retries=2))
    client._session.post = MagicMock(
        side_effect=[
            _make_resp([{"i": 0, "text": "سلام"}, {"i": 2, "text": "خداحافظ"}]),
            _make_resp([]),
            _make_resp([]),
            _make_resp([]),
        ]
    )
    with pytest.raises(GeminiIncompleteTranslationError) as exc_info:
        client.translate_segments(segs, "en", "fa")
    assert exc_info.value.missing_indices == [1]


def test_duplicate_ids_rejected_and_recovered_via_split():
    segs = [Segment(i * 2.0, i * 2.0 + 1.5, f"Line {i}") for i in range(4)]
    call_count = 0

    def fake_post(url, headers=None, json=None, timeout=None, verify=True):
        nonlocal call_count
        import json as _j

        call_count += 1
        req_items = _j.loads(json["contents"][0]["parts"][0]["text"])
        if call_count == 1:
            # Return duplicate id 0
            return _make_resp([
                {"i": 0, "text": "خط ۰"},
                {"i": 0, "text": "خط ۰ تکراری"},
                {"i": 1, "text": "خط ۱"},
                {"i": 2, "text": "خط ۲"},
                {"i": 3, "text": "خط ۳"},
            ])
        return _make_resp([{"i": it["i"], "text": f"ترجمه {it['i']}"} for it in req_items])

    client = GeminiClient("test-key")
    client._session.post = fake_post
    out = client.translate_segments(segs, "en", "fa")
    assert [s.text for s in out] == ["ترجمه 0", "ترجمه 1", "ترجمه 2", "ترجمه 3"]
    assert call_count == 3  # 1 failed full batch + 2 split halves


def test_unknown_out_of_range_ids_rejected_and_recovered():
    segs = [Segment(0.0, 1.0, "A"), Segment(1.0, 2.0, "B")]
    call_count = 0

    def fake_post(url, headers=None, json=None, timeout=None, verify=True):
        nonlocal call_count
        import json as _j

        call_count += 1
        req_items = _j.loads(json["contents"][0]["parts"][0]["text"])
        if call_count == 1:
            return _make_resp([{"i": 0, "text": "الف"}, {"i": 999, "text": "خارج از بازه"}])
        return _make_resp([{"i": it["i"], "text": f"T{it['i']}"} for it in req_items])

    client = GeminiClient("test-key")
    client._session.post = fake_post
    out = client.translate_segments(segs, "en", "fa")
    assert [s.text for s in out] == ["T0", "T1"]


def test_out_of_order_ids_reconstructed_in_original_order():
    segs = [
        Segment(0.0, 1.5, "First"),
        Segment(2.0, 3.5, "Second"),
        Segment(4.0, 5.5, "Third"),
    ]
    client = GeminiClient("test-key")
    client._session.post = MagicMock(
        return_value=_make_resp([
            {"i": 2, "text": "سوم"},
            {"i": 0, "text": "اول"},
            {"i": 1, "text": "دوم"},
        ])
    )
    out = client.translate_segments(segs, "en", "fa")
    assert [s.text for s in out] == ["اول", "دوم", "سوم"]
    assert [(s.start, s.end) for s in out] == [(0.0, 1.5), (2.0, 3.5), (4.0, 5.5)]


def test_empty_translation_for_non_empty_cue_retried_and_rejected_if_persists():
    segs = [Segment(0.0, 2.0, "Hello"), Segment(2.0, 4.0, "World")]
    client = GeminiClient("test-key", retry_policy=RetryPolicy(max_translation_retries=1))
    client._session.post = MagicMock(
        side_effect=[
            _make_resp([{"i": 0, "text": "سلام"}, {"i": 1, "text": "   "}]),
            _make_resp([{"i": 1, "text": ""}]),
            _make_resp([{"i": 1, "text": ""}]),
        ]
    )
    with pytest.raises(GeminiIncompleteTranslationError) as exc_info:
        client.translate_segments(segs, "en", "fa")
    assert exc_info.value.missing_indices == [1]


def test_valid_unchanged_proper_nouns_numbers_and_mixed_persian_english_accepted():
    """Legitimate unchanged text (names, brands, numbers) explicitly returned for that ID MUST be accepted."""
    segs = [
        Segment(0.0, 2.0, "NASA"),
        Segment(2.0, 4.0, "2026"),
        Segment(4.0, 6.0, "Python 3.12"),
        Segment(6.0, 8.0, "سلام GitHub 2026"),
    ]
    client = GeminiClient("test-key")
    client._session.post = MagicMock(
        return_value=_make_resp([
            {"i": 0, "text": "NASA"},
            {"i": 1, "text": "2026"},
            {"i": 2, "text": "Python 3.12"},
            {"i": 3, "text": "Hello GitHub 2026"},
        ])
    )
    out = client.translate_segments(segs, "en", "fa")
    assert [s.text for s in out] == ["NASA", "2026", "Python 3.12", "Hello GitHub 2026"]


def test_invalid_json_recovers_by_splitting_batch():
    segs = [Segment(float(i), float(i + 1), f"Cue {i}") for i in range(16)]
    calls = 0

    def fake_post(url, headers=None, json=None, timeout=None, verify=True):
        nonlocal calls
        import json as _j

        calls += 1
        req_items = _j.loads(json["contents"][0]["parts"][0]["text"])
        if len(req_items) > 8:
            resp = MagicMock(spec=requests.Response)
            resp.status_code = 200
            resp.headers = {}
            resp.json.return_value = {
                "candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "[{broken"}]}}],
                "usageMetadata": {"totalTokenCount": 50},
            }
            return resp
        return _make_resp([{"i": it["i"], "text": f"ترجمه {it['i']}"} for it in req_items])

    client = GeminiClient("test-key")
    client._session.post = fake_post
    out = client.translate_segments(segs, "en", "fa")
    assert len(out) == 16
    assert out[15].text == "ترجمه 15"
    assert calls == 3  # 16 failed -> 8 + 8 succeeded


def test_large_subtitle_batch_across_multiple_batches():
    segs = [Segment(i * 1.5, i * 1.5 + 1.0, f"Sentence {i}") for i in range(450)]
    calls = 0

    def fake_post(url, headers=None, json=None, timeout=None, verify=True):
        nonlocal calls
        import json as _j

        calls += 1
        req_items = _j.loads(json["contents"][0]["parts"][0]["text"])
        return _make_resp([{"i": it["i"], "text": f"جمله {it['i']}"} for it in req_items])

    client = GeminiClient("test-key")
    client._session.post = fake_post
    out = client.translate_segments(segs, "en", "fa")
    assert len(out) == 450
    assert calls == 3
    assert out[0].text == "جمله 0"
    assert out[449].text == "جمله 449"


def test_cancellation_during_translation_retry_stops_immediately():
    cancel = threading.Event()
    segs = [Segment(0.0, 2.0, "Hello"), Segment(2.0, 4.0, "World")]
    calls = 0

    def fake_post(url, headers=None, json=None, timeout=None, verify=True):
        nonlocal calls
        calls += 1
        # Simulate user cancelling while first partial response is processed
        cancel.set()
        return _make_resp([{"i": 0, "text": "سلام"}])  # Missing cue 1

    client = GeminiClient("test-key", cancel_event=cancel)
    client._session.post = fake_post
    with pytest.raises(GeminiCancelledError):
        client.translate_segments(segs, "en", "fa")
    assert calls == 1
