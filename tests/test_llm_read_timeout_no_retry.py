"""A model that is slow to answer is waited for once, and the player hears why before the browser gives up."""

import asyncio
from pathlib import Path
import re

import httpx
import pytest

from galgame2voice.adapters import base
from galgame2voice.adapters.base import ChatMessage
from galgame2voice.adapters.llm import anthropic_adapter, openai_adapter
from galgame2voice.utils.error_diagnostics import chat_error_payload
from galgame2voice.utils.http_client import close_shared_async_clients

MESSAGES = [ChatMessage(role="user", content="こんにちは")]


def _adapter(kind, base_url, **kwargs):
    if kind == "openai":
        return openai_adapter.OpenAICompatibleLLMAdapter(api_key="sk-synthetic", base_url=base_url + "/v1", allow_private=True, **kwargs)
    return anthropic_adapter.AnthropicAdapter(api_key="sk-ant-synthetic", base_url=base_url, allow_private=True, **kwargs)


async def _drain(adapter):
    return "".join([t async for t in adapter.stream_chat(MESSAGES, model="m", max_retries=3, base_delay=0.01)])


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
@pytest.mark.parametrize("headers_first", [False, True], ids=["before-headers", "before-first-token"])
async def test_silent_model_is_asked_once_and_reports_local_timeout(monkeypatch, kind, headers_first):
    """Ollama loading a model sits silent; resending the request only pays for it again."""
    monkeypatch.setattr(base, "STREAM_READ_TIMEOUT_S", 0.3, raising=False)
    requests = 0
    release = asyncio.Event()

    async def handle(reader, writer):
        nonlocal requests
        await reader.readuntil(b"\r\n\r\n")
        requests += 1
        if headers_first:
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n")
            await writer.drain()
        await release.wait()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    try:
        with pytest.raises(RuntimeError) as caught:
            await asyncio.wait_for(_drain(_adapter(kind, url)), 10)
    finally:
        release.set()
        server.close()
        await close_shared_async_clients()

    assert requests == 1
    payload = chat_error_payload(caught.value, provider_id="custom" if kind == "openai" else "anthropic")
    assert payload["error_code"] == "NETWORK_TIMEOUT"
    assert "本机模型响应超时" in payload["error"]


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
async def test_connect_failures_are_still_retried(monkeypatch, kind):
    module = openai_adapter if kind == "openai" else anthropic_adapter
    calls = []

    def handle(request):
        calls.append(request.extensions.get("timeout"))
        if len(calls) == 1:
            raise httpx.ConnectError("connection refused", request=request)
        if kind == "openai":
            body = 'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'
        else:
            body = 'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"ok"}}\n\ndata: {"type":"message_stop"}\n\n'
        return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"}, request=request)

    monkeypatch.setattr(module, "create_async_client", lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False))
    try:
        assert await _drain(_adapter(kind, "https://synthetic.invalid")) == "ok"
    finally:
        await close_shared_async_clients()
    assert len(calls) == 2
    timeout = calls[0]
    assert timeout["connect"] <= 15 and timeout["read"] == base.STREAM_READ_TIMEOUT_S


def test_stream_read_timeout_fits_inside_the_browser_idle_budget():
    """The server's own timeout message must reach the page before the browser's generic one."""
    source = (Path(__file__).resolve().parents[1] / "frontend/src/ai.js").read_text(encoding="utf-8")
    idle = re.search(r"idleTimeoutMs\s*=\s*(\d+)", source)
    assert idle is not None
    assert base.STREAM_READ_TIMEOUT_S * 1000 < int(idle[1]) - 5000
