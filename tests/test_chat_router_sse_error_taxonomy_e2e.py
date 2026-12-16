"""E2E tests for error diagnostics taxonomy and zero API-key leakage in chat SSE payloads."""

from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest

from galgame2voice.adapters.base import StreamIncompleteError, StreamTruncatedError
from galgame2voice.utils.error_diagnostics import (
    ConfigurationSelectionError,
    EmptyReplyError,
    STREAM_TRUNCATED_ON_LENGTH,
    chat_error_payload,
    format_provider_error,
)


@pytest.mark.parametrize(
    ("status_code", "expected_retryable"),
    [
        (401, False),
        (403, False),
        (404, False),
        (429, True),
        (500, True),
        (502, True),
        (503, True),
        (529, True),
    ],
)
def test_http_status_diagnostics_taxonomy(status_code: int, expected_retryable: bool) -> None:
    payload = chat_error_payload(
        RuntimeError(f"API returned status {status_code}: upstream error"),
        provider_id="openai",
        api_key_configured=True,
    )
    assert payload["status_code"] == status_code
    assert payload["retryable"] is expected_retryable
    assert payload["diagnostic_code"]
    assert payload["summary_zh"]
    assert payload["action_zh"]


def test_timeout_and_stream_exception_taxonomy() -> None:
    connect_payload = chat_error_payload(httpx.ConnectTimeout("connect timed out"), provider_id="openai")
    assert connect_payload["retryable"] is True
    assert connect_payload["summary_zh"]
    assert connect_payload["action_zh"]

    read_payload = chat_error_payload(httpx.ReadTimeout("read timed out"), provider_id="openai")
    assert read_payload["retryable"] is True
    assert read_payload["summary_zh"]

    incomplete_payload = chat_error_payload(StreamIncompleteError("stream interrupted"), provider_id="openai")
    assert incomplete_payload["diagnostic_code"]
    assert incomplete_payload["summary_zh"]

    truncated_payload = chat_error_payload(
        StreamTruncatedError(STREAM_TRUNCATED_ON_LENGTH, stopped_on_length=True),
        provider_id="openai",
    )
    assert truncated_payload["diagnostic_code"]
    assert truncated_payload["summary_zh"]

    empty_payload = chat_error_payload(EmptyReplyError("empty", stopped_on_length=True), provider_id="openai")
    assert empty_payload["diagnostic_code"] == "EMPTY_REPLY_LENGTH_LIMIT"

    cfg_payload = chat_error_payload(
        ConfigurationSelectionError("no model", error_code="NO_MODEL_CONFIGURED", status_code=400)
    )
    assert cfg_payload["diagnostic_code"] == "NO_MODEL_CONFIGURED"
    assert cfg_payload["status_code"] == 400


@pytest.mark.parametrize(
    "secret",
    [
        "sk-proj-supersecret1234567890",
        "sk-ant-api03-supersecret987654321",
        "Bearer sk-live-secret-token-xyz",
    ],
)
def test_zero_api_key_leakage_in_diagnostics_and_sse_payload(secret: str) -> None:
    raw_exc = RuntimeError(f"API returned status 401: invalid key {secret}")
    diag = format_provider_error(provider_id="openai", status_code=401, raw_error=raw_exc, api_key_configured=True)
    payload = chat_error_payload(raw_exc, provider_id="openai", api_key_configured=True)

    assert secret not in json.dumps(diag, ensure_ascii=False)
    assert secret not in json.dumps(payload, ensure_ascii=False)


def test_chat_stream_router_emits_sanitized_sse_error_event() -> None:
    from fastapi.testclient import TestClient
    from galgame2voice.main import app

    secret = "sk-proj-router-leak-check-9999"

    class _FakeChatService:
        async def stream_chat(self, **kwargs):
            yield {"event": "error", "data": chat_error_payload(RuntimeError(f"API returned status 401: bad key {secret}"), provider_id="openai")}

    with patch("galgame2voice.routers.chat.get_chat_service", return_value=_FakeChatService()):
        with TestClient(app, base_url="http://127.0.0.1:8080") as client:
            resp = client.post(
                "/api/chat/stream",
                json={
                    "prompt": "hello",
                    "session_id": "sess_err_tax_1",
                },
            )
    assert resp.status_code == 200
    body = resp.text
    assert "event: error" in body
    assert secret not in body
