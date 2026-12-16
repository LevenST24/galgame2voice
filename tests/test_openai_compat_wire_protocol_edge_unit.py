"""Unit tests for OpenAI-compatible SSE wire-protocol edge cases."""

from __future__ import annotations

from collections.abc import AsyncIterator
import json
from typing import Any

import httpx
import pytest

from galgame2voice.adapters.base import (
    ChatMessage,
    bind_stream_progress_hook,
    iter_text_lines,
    reset_stream_progress_hook,
)
from galgame2voice.adapters.llm.openai_adapter import OpenAICompatibleLLMAdapter
from galgame2voice.utils.error_diagnostics import StreamIncompleteError, StreamTruncatedError


class _ChunkedByteStream(httpx.AsyncByteStream):
    """Yields pre-split raw byte chunks to simulate arbitrary TCP/TLS frame boundaries."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


def _sse_data(payload: dict[str, Any] | str) -> str:
    if isinstance(payload, str):
        return f"data: {payload}\n\n"
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


@pytest.mark.asyncio
async def test_openai_split_multibyte_utf8_sse_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    """Multi-byte UTF-8 characters split across HTTP byte chunks decode cleanly."""
    text = "你好🎭世界"
    raw_sse = (
        _sse_data({"choices": [{"delta": {"content": text}}]})
        + _sse_data({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        + _sse_data("[DONE]")
    ).encode("utf-8")

    # Split inside a multi-byte UTF-8 sequence.
    marker = "你好".encode("utf-8")
    split_at = raw_sse.index(marker) + 1
    chunks = [raw_sse[:split_at], raw_sse[split_at : split_at + 4], raw_sse[split_at + 4 :]]

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream; charset=utf-8"},
            stream=_ChunkedByteStream(chunks),
        )

    transport = httpx.MockTransport(_handler)
    monkeypatch.setattr(
        "galgame2voice.adapters.llm.openai_adapter.get_llm_http_client",
        lambda *args, **kwargs: httpx.AsyncClient(transport=transport),
    )

    adapter = OpenAICompatibleLLMAdapter(api_key="sk-test", base_url="https://api.openai.com/v1")
    tokens: list[str] = []
    async for tok in adapter.stream_chat([ChatMessage(role="user", content="hi")], model="gpt-4o"):
        tokens.append(tok)

    assert "".join(tokens) == text
    assert adapter.last_finish_reason == "stop"


@pytest.mark.asyncio
async def test_openai_reasoning_content_and_content_interleaving() -> None:
    """Reasoning deltas trigger progress hook without leaking into yielded content."""
    sse = (
        _sse_data({"choices": [{"delta": {"reasoning_content": "   "}}]})
        + _sse_data({"choices": [{"delta": {"reasoning_content": "step 1"}}]})
        + _sse_data({"choices": [{"delta": {"content": "Hello "}}]})
        + _sse_data({"choices": [{"delta": {"reasoning": "step 2"}}]})
        + _sse_data({"choices": [{"delta": {"content": "world"}}]})
        + _sse_data({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        + _sse_data("[DONE]")
    )

    stages: list[str] = []
    hook_token = bind_stream_progress_hook(stages.append)
    try:
        adapter = OpenAICompatibleLLMAdapter(api_key="sk-test")
        tokens = [tok async for tok in adapter._consume_sse_stream(iter_text_lines(sse))]
    finally:
        reset_stream_progress_hook(hook_token)

    assert tokens == ["Hello ", "world"]
    assert stages == ["thinking", "thinking"]
    assert adapter.last_finish_reason == "stop"


@pytest.mark.asyncio
async def test_openai_done_ignores_trailing_garbage() -> None:
    """Stream terminates immediately at [DONE] and ignores any trailing lines."""
    sse = (
        _sse_data({"choices": [{"delta": {"content": "ok"}}]})
        + "data:   [DONE]  \n\n"
        + _sse_data({"choices": [{"delta": {"content": "should_not_appear"}}]})
        + "data: {malformed-json\n\n"
    )
    adapter = OpenAICompatibleLLMAdapter(api_key="sk-test")
    tokens = [tok async for tok in adapter._consume_sse_stream(iter_text_lines(sse))]
    assert tokens == ["ok"]


@pytest.mark.asyncio
async def test_openai_usage_only_chunk_preserves_finish_reason() -> None:
    """A trailing usage-only chunk with empty choices does not clobber finish_reason."""
    sse = (
        _sse_data({"choices": [{"delta": {"content": "done"}}]})
        + _sse_data({"choices": [{"delta": {}, "finish_reason": "stop"}]})
        + _sse_data({"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 1}})
        + _sse_data("[DONE]")
    )
    adapter = OpenAICompatibleLLMAdapter(api_key="sk-test")
    tokens = [tok async for tok in adapter._consume_sse_stream(iter_text_lines(sse))]
    assert tokens == ["done"]
    assert adapter.last_finish_reason == "stop"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("finish_reason", "exc_type", "stopped_on_length"),
    [
        ("length", StreamTruncatedError, True),
        ("content_filter", StreamTruncatedError, False),
        ("insufficient_system_resource", StreamIncompleteError, None),
        ("network_error", StreamIncompleteError, None),
    ],
)
async def test_openai_finish_reason_error_edges(
    finish_reason: str,
    exc_type: type[Exception],
    stopped_on_length: bool | None,
) -> None:
    """Truncated or interrupted finish_reason values raise the expected stream error."""
    sse = (
        _sse_data({"choices": [{"delta": {"content": "partial"}}]})
        + _sse_data({"choices": [{"delta": {}, "finish_reason": finish_reason}]})
        + _sse_data("[DONE]")
    )
    adapter = OpenAICompatibleLLMAdapter(api_key="sk-test")
    with pytest.raises(exc_type) as exc_info:
        async for _ in adapter._consume_sse_stream(iter_text_lines(sse)):
            pass
    if stopped_on_length is not None:
        assert isinstance(exc_info.value, StreamTruncatedError)
        assert exc_info.value.stopped_on_length is stopped_on_length


@pytest.mark.asyncio
async def test_openai_abrupt_eof_without_done_raises_incomplete() -> None:
    """An abrupt EOF without [DONE] or finish_reason raises StreamIncompleteError."""
    sse = _sse_data({"choices": [{"delta": {"content": "partial"}}]})
    adapter = OpenAICompatibleLLMAdapter(api_key="sk-test")
    with pytest.raises(StreamIncompleteError):
        async for _ in adapter._consume_sse_stream(iter_text_lines(sse)):
            pass
