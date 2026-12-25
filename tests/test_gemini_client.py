"""Unit and fault-injection tests for GeminiClient HTTP lifecycle, retries, response validation, and privacy."""
from __future__ import annotations

import json
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests

from app.gemini_client import (
    DEFAULT_MODEL,
    GeminiCancelledError,
    GeminiClient,
    GeminiError,
    GeminiRetryableError,
    ModelConfig,
    RetryPolicy,
    _parse_retry_after,
    _sanitize_error_text,
)


def _mock_response(status_code: int = 200, payload=None, text: str = "", headers=None):
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    resp.headers = headers or {}
    if payload is not None:
        resp.json.return_value = payload
        resp.text = text or json.dumps(payload)
    else:
        resp.json.side_effect = ValueError("not json")
        resp.text = text
    return resp


def _ok_payload(items, finish_reason="STOP", total_tokens=123, extra_parts=None):
    parts = list(extra_parts or [])
    parts.append({"text": json.dumps(items, ensure_ascii=False)})
    return {
        "candidates": [{"finishReason": finish_reason, "content": {"parts": parts}}],
        "usageMetadata": {"totalTokenCount": total_tokens},
    }


def test_missing_api_key_raises():
    with pytest.raises(GeminiError):
        GeminiClient("")
    with pytest.raises(GeminiError):
        GeminiClient("   ")


def test_session_reuse_and_clean_close(tmp_path: Path):
    audio = tmp_path / "c.mp3"
    audio.write_bytes(b"\xff\xfb\x90\x00" * 100)
    tokens: list[int] = []

    with GeminiClient("AIzaFakeSecretKey1234567890", on_tokens=tokens.append) as client:
        mock_post = MagicMock(
            return_value=_mock_response(
                200,
                _ok_payload(
                    [{"start": 0.0, "end": 2.0, "original": "Hi", "translated": "سلام"}],
                    total_tokens=250,
                ),
            )
        )
        client._session.post = mock_post
        orig, tr = client.transcribe_translate_chunk(audio, "en", "fa", chunk_duration=10.0)
        assert len(orig) == 1 and orig[0].text == "Hi"
        assert len(tr) == 1 and tr[0].text == "سلام"
        assert tokens == [250]
        # Verify auth is passed via header (not URL) and TLS verification is True.
        call_args = mock_post.call_args
        assert "AIzaFakeSecretKey" not in call_args.args[0]
        assert call_args.kwargs["headers"]["x-goog-api-key"] == "AIzaFakeSecretKey1234567890"
        assert call_args.kwargs["verify"] is True
        assert isinstance(call_args.kwargs["timeout"], tuple)
    assert client._closed is True


def test_thought_parts_ignored_and_multiple_text_parts_concatenated(tmp_path: Path):
    audio = tmp_path / "c.mp3"
    audio.write_bytes(b"audio-bytes")
    client = GeminiClient("test-key")
    payload = {
        "candidates": [{
            "finishReason": "STOP",
            "content": {
                "parts": [
                    {"thought": True, "text": "Let me think... [not valid json"},
                    {"text": '[{"start": 0.0, "end": 1.5, '},
                    {"text": '"original": "Hello", "translated": "سلام"}]'},
                ]
            },
        }],
        "usageMetadata": {"totalTokenCount": 90},
    }
    client._session.post = MagicMock(return_value=_mock_response(200, payload))
    orig, tr = client.transcribe_translate_chunk(audio, "en", "fa", chunk_duration=10.0)
    assert len(orig) == 1 and orig[0].text == "Hello"
    assert len(tr) == 1 and tr[0].text == "سلام"


@pytest.mark.parametrize("status_code", [429, 500, 502, 503, 504])
def test_transient_http_errors_retried_with_backoff_and_retry_after(status_code: int):
    sleeps: list[float] = []
    retries: list[tuple] = []
    client = GeminiClient(
        "test-key",
        retry_policy=RetryPolicy(max_attempts=3, base_delay_seconds=1.0, max_delay_seconds=10.0),
        sleep_fn=sleeps.append,
        on_retry=lambda att, mx, wait, reason: retries.append((att, mx, wait, reason)),
    )
    ok_resp = _mock_response(200, _ok_payload([{"i": 0, "text": "سلام"}]))
    err_resp = _mock_response(
        status_code,
        {"error": {"message": "temporary error"}},
        headers={"Retry-After": "2"} if status_code == 429 else {},
    )
    client._session.post = MagicMock(side_effect=[err_resp, ok_resp])

    items = client._generate({"contents": []}, retryable_on_parse_failure=True)
    assert items == [{"i": 0, "text": "سلام"}]
    assert len(sleeps) == 1
    assert len(retries) == 1
    if status_code == 429:
        assert sleeps[0] >= 2.0


@pytest.mark.parametrize("status_code", [400, 401, 403, 404])
def test_permanent_http_errors_never_retried(status_code: int):
    sleeps: list[float] = []
    client = GeminiClient("AIzaMySecretKey99999999", sleep_fn=sleeps.append)
    err_resp = _mock_response(
        status_code,
        {"error": {"message": "Invalid key AIzaMySecretKey99999999"}},
    )
    mock_post = MagicMock(return_value=err_resp)
    client._session.post = mock_post

    with pytest.raises(GeminiError) as exc_info:
        client._generate({"contents": []})

    assert mock_post.call_count == 1
    assert sleeps == []
    # Secret API key must never leak into error messages.
    assert "AIzaMySecretKey99999999" not in str(exc_info.value)


def test_network_timeout_and_connection_error_retried_up_to_limit():
    sleeps: list[float] = []
    client = GeminiClient(
        "test-key",
        retry_policy=RetryPolicy(max_attempts=3, base_delay_seconds=0.5),
        sleep_fn=sleeps.append,
    )
    mock_post = MagicMock(
        side_effect=[
            requests.exceptions.Timeout("read timed out"),
            requests.exceptions.ConnectionError("dns failed"),
            _mock_response(200, _ok_payload([])),
        ]
    )
    client._session.post = mock_post
    items = client._generate({"contents": []})
    assert items == []
    assert mock_post.call_count == 3
    assert len(sleeps) == 2


def test_total_retry_duration_budget_stops_retries():
    now = [0.0]

    def fake_clock():
        return now[0]

    def fake_sleep(s: float):
        now[0] += s

    client = GeminiClient(
        "test-key",
        retry_policy=RetryPolicy(
            max_attempts=10,
            base_delay_seconds=20.0,
            max_delay_seconds=30.0,
            max_total_retry_seconds=25.0,
        ),
        clock=fake_clock,
        sleep_fn=fake_sleep,
    )
    mock_post = MagicMock(return_value=_mock_response(503, {"error": {"message": "overloaded"}}))
    client._session.post = mock_post

    with pytest.raises(GeminiError):
        client._generate({"contents": []})
    assert mock_post.call_count < 10
    assert now[0] <= 25.0 + 1e-6


def test_cancellation_during_retry_backoff():
    cancel = threading.Event()
    client = GeminiClient(
        "test-key",
        retry_policy=RetryPolicy(max_attempts=4, base_delay_seconds=5.0),
        cancel_event=cancel,
    )
    client._session.post = MagicMock(return_value=_mock_response(503, {"error": {"message": "busy"}}))

    def trigger_cancel():
        cancel.set()

    timer = threading.Timer(0.05, trigger_cancel)
    timer.start()
    try:
        with pytest.raises(GeminiCancelledError):
            client._generate({"contents": []})
    finally:
        timer.cancel()


@pytest.mark.parametrize("finish_reason", ["SAFETY", "RECITATION", "PROHIBITED_CONTENT"])
def test_safety_finish_reasons_fail_non_retryably(finish_reason: str):
    client = GeminiClient("test-key")
    client._session.post = MagicMock(
        return_value=_mock_response(200, _ok_payload([], finish_reason=finish_reason))
    )
    with pytest.raises(GeminiError) as exc_info:
        client._generate({"contents": []}, retryable_on_parse_failure=True)
    assert not isinstance(exc_info.value, GeminiRetryableError)


def test_max_tokens_finish_reason_raises_retryable_when_enabled():
    tokens: list[int] = []
    client = GeminiClient("test-key", on_tokens=tokens.append)
    client._session.post = MagicMock(
        return_value=_mock_response(
            200,
            _ok_payload([{"i": 0, "text": "partial"}], finish_reason="MAX_TOKENS", total_tokens=400),
        )
    )
    with pytest.raises(GeminiRetryableError):
        client._generate({"contents": []}, retryable_on_parse_failure=True)
    # Usage tokens must still be recorded even when response is truncated.
    assert tokens == [400]


def test_prompt_feedback_block_reason_raises_non_retryable():
    client = GeminiClient("test-key")
    client._session.post = MagicMock(
        return_value=_mock_response(200, {"candidates": [], "promptFeedback": {"blockReason": "SAFETY"}})
    )
    with pytest.raises(GeminiError) as exc_info:
        client._generate({"contents": []}, retryable_on_parse_failure=True)
    assert not isinstance(exc_info.value, GeminiRetryableError)


@pytest.mark.parametrize(
    "payload",
    [
        {"candidates": []},
        {"candidates": [{"finishReason": "STOP", "content": {"parts": []}}]},
        {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "not json"}]}}]},
        {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "{\"not\": \"array\"}"}]}}]},
    ],
)
def test_malformed_candidate_payloads_rejected(payload: dict):
    client = GeminiClient("test-key")
    client._session.post = MagicMock(return_value=_mock_response(200, payload))
    with pytest.raises(GeminiRetryableError):
        client._generate({"contents": []}, retryable_on_parse_failure=True)


def test_non_json_200_response_handled_safely():
    client = GeminiClient("test-key")
    client._session.post = MagicMock(return_value=_mock_response(200, payload=None, text="<html>proxy error</html>"))
    with pytest.raises(GeminiRetryableError):
        client._generate({"contents": []}, retryable_on_parse_failure=True)


def test_oversized_audio_chunk_rejected_before_upload(tmp_path: Path):
    big = tmp_path / "huge.mp3"
    big.write_bytes(b"0" * 50_000)
    cfg = ModelConfig(model_id=DEFAULT_MODEL.model_id, max_inline_request_bytes=40_000)
    client = GeminiClient("test-key", model_config=cfg)
    mock_post = MagicMock()
    client._session.post = mock_post
    with pytest.raises(GeminiError, match="limit"):
        client.transcribe_translate_chunk(big, "en", "fa")
    assert mock_post.call_count == 0


def test_retry_after_and_error_sanitization_helpers():
    assert _parse_retry_after("5") == pytest.approx(5.0)
    assert _parse_retry_after("-3") is None
    assert _parse_retry_after("invalid") is None
    sanitized = _sanitize_error_text("Error with secret AIzaAbCdEfGhIjKlMnOpQr and \x00ctrl", "my-secret")
    assert "AIzaAbCdEfGhIjKlMnOpQr" not in sanitized
    assert "\x00" not in sanitized
