"""Anthropic's 529 overloaded_error is a transient overload and must be retried like a 503."""

import httpx
import pytest

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.adapters.llm import anthropic_adapter
from galgame2voice.security import url_guard

OVERLOADED = '{"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}'
STREAM_OK = (
    'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,'
    '"delta":{"type":"text_delta","text":"嗯"}}\n\n'
    'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n'
    'event: message_stop\ndata: {"type":"message_stop"}\n\n'
)


@pytest.mark.parametrize("status", [503, 529])
async def test_overloaded_status_is_retried(monkeypatch, status):
    calls = []

    def handle(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(status, text=OVERLOADED, request=request)
        return httpx.Response(
            200, text=STREAM_OK, headers={"content-type": "text/event-stream"}, request=request
        )

    async def allow(*args, **kwargs):
        return None

    async def no_wait(*args, **kwargs):
        return None

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(url_guard, "assert_llm_url_safe", allow)
    monkeypatch.setattr(anthropic_adapter, "get_shared_async_client", lambda factory=None, **k: client)
    monkeypatch.setattr(anthropic_adapter.asyncio, "sleep", no_wait)
    adapter = anthropic_adapter.AnthropicAdapter(api_key="sk-ant-test")
    out = []
    try:
        async for token in adapter.stream_chat(
            [ChatMessage(role="user", content="你好")], model="claude-sonnet-5-5"
        ):
            out.append(token)
    finally:
        await client.aclose()

    assert "".join(out) == "嗯"
    assert len(calls) == 2
