"""Unit tests for Anthropic SSE wire-protocol edge cases."""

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
from galgame2voice.adapters.llm.anthropic_adapter import AnthropicAdapter
from galgame2voice.utils.error_diagnostics import StreamIncompleteError, StreamTruncatedError


class _ChunkedByteStream(httpx.AsyncByteStream):
    """Yields pre-split raw byte chunks to simulate arbitrary TCP/TLS frame boundaries."""

    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk


def _sse_event(event_type: str, payload: dict[str, Any]) -> str:
    return f"event: {event_type}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


@pytest.mark.asyncio
async def test_anthropic_split_multibyte_utf8_sse_frames(monkeypatch: pytest.MonkeyPatch) -> None:
    """Multi-byte UTF-8 characters split across HTTP byte chunks decode cleanly."""
    text = "こんにちは🎭"
    raw_sse = (
        _sse_event("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}})
        + _sse_event("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}})
        + _sse_event("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 5}})
        + _sse_event("message_stop", {"type": "message_stop"})
    ).encode("utf-8")

    marker = "こん".encode("utf-8")
    split_at = raw_sse.index(marker) + 1
    chunks = [raw_sse[:split_at], raw_sse[split_at : split_at + 5], raw_sse[split_at + 5 :]]

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream; charset=utf-8"},
            stream=_ChunkedByteStream(chunks),
        )

    transport = httpx.MockTransport(_handler)
    monkeypatch.setattr(
        "galgame2voice.adapters.llm.anthropic_adapter.get_llm_http_client",
        lambda *args, **kwargs: httpx.AsyncClient(transport=transport),
    )

    adapter = AnthropicAdapter(api_key="sk-ant-test")
    tokens: list[str] = []
    async for tok in adapter.stream_chat([ChatMessage(role="user", content="hi")]):
        tokens.append(tok)

    assert "".join(tokens) == text
    assert adapter.last_finish_reason == "end_turn"


@pytest.mark.asyncio
async def test_anthropic_thinking_block_transitions_and_progress_hook() -> None:
    """Thinking-block deltas emit thinking progress without leaking into text output."""
    sse = (
        _sse_event("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}})
        + _sse_event("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "   "}})
        + _sse_event("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "internal thought"}})
        + _sse_event("content_block_stop", {"type": "content_block_stop", "index": 0})
        + _sse_event("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}})
        + _sse_event("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Final "}})
        + _sse_event("content_block_delta", {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "answer"}})
        + _sse_event("content_block_stop", {"type": "content_block_stop", "index": 1})
        + _sse_event("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 12}})
        + _sse_event("message_stop", {"type": "message_stop"})
    )

    stages: list[str] = []
    hook_token = bind_stream_progress_hook(stages.append)
    try:
        adapter = AnthropicAdapter(api_key="sk-ant-test")
        tokens = [tok async for tok in adapter._consume_sse_stream(iter_text_lines(sse))]
    finally:
        reset_stream_progress_hook(hook_token)

    assert tokens == ["Final ", "answer"]
    assert stages == ["thinking"]
    assert adapter.last_finish_reason == "end_turn"


@pytest.mark.asyncio
async def test_anthropic_done_ignores_trailing_garbage() -> None:
    """[DONE] terminates the stream and ignores any trailing SSE frames."""
    sse = (
        _sse_event("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}})
        + "data: [DONE]\n\n"
        + _sse_event("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "trailing"}})
        + "data: {not-json\n\n"
    )
    adapter = AnthropicAdapter(api_key="sk-ant-test")
    tokens = [tok async for tok in adapter._consume_sse_stream(iter_text_lines(sse))]
    assert tokens == ["ok"]


@pytest.mark.asyncio
async def test_anthropic_max_tokens_stop_reason_raises_truncated() -> None:
    """stop_reason='max_tokens' after yielding text raises StreamTruncatedError."""
    sse = (
        _sse_event("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "cut"}})
        + _sse_event("message_delta", {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}, "usage": {"output_tokens": 1024}})
        + _sse_event("message_stop", {"type": "message_stop"})
    )
    adapter = AnthropicAdapter(api_key="sk-ant-test")
    with pytest.raises(StreamTruncatedError) as exc_info:
        async for _ in adapter._consume_sse_stream(iter_text_lines(sse)):
            pass
    assert exc_info.value.stopped_on_length is True


@pytest.mark.asyncio
async def test_anthropic_abrupt_eof_raises_incomplete() -> None:
    """An abrupt EOF without message_stop, [DONE], or stop_reason raises StreamIncompleteError."""
    sse = _sse_event("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "partial"}})
    adapter = AnthropicAdapter(api_key="sk-ant-test")
    with pytest.raises(StreamIncompleteError):
        async for _ in adapter._consume_sse_stream(iter_text_lines(sse)):
            pass


@pytest.mark.asyncio
async def test_anthropic_stream_error_event_raises_runtime_error() -> None:
    """An explicit Anthropic SSE error event raises RuntimeError."""
    sse = _sse_event("error", {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
    adapter = AnthropicAdapter(api_key="sk-ant-test")
    with pytest.raises(RuntimeError, match="Anthropic stream error"):
        async for _ in adapter._consume_sse_stream(iter_text_lines(sse)):
            pass
