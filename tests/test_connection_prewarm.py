"""The connection to a cloud model is opened while the player types, and the message then uses it."""

import asyncio

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.adapters.llm import connection_prewarm
from galgame2voice.adapters.llm.anthropic_adapter import AnthropicAdapter
from galgame2voice.adapters.llm.openai_adapter import OpenAICompatibleLLMAdapter
from galgame2voice.main import create_app
from galgame2voice.utils.http_client import close_shared_async_clients

OPENAI = b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
ANTHROPIC = (b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"ok"}}\n\n'
             b'data: {"type":"message_stop"}\n\n')


async def _provider(body):
    seen = []
    connections = []

    async def handle(reader, writer):
        connections.append(writer)
        try:
            while True:
                head = (await reader.readuntil(b"\r\n\r\n")).decode().lower()
                seen.append(head)
                if head.startswith("head "):
                    writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 9\r\n\r\n")
                else:
                    length = int(head.split("content-length: ")[1].split("\r\n")[0])
                    await reader.readexactly(length)
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}", seen, connections


@pytest.mark.parametrize("kind", ["openai", "anthropic"])
async def test_the_message_uses_the_connection_opened_while_typing(monkeypatch, kind):
    monkeypatch.setattr(connection_prewarm, "is_local_or_lan_url", lambda url: False)
    server, url, seen, connections = await _provider(OPENAI if kind == "openai" else ANTHROPIC)
    if kind == "openai":
        adapter = OpenAICompatibleLLMAdapter(api_key="sk-synthetic", base_url=url + "/v1", allow_private=True)
    else:
        adapter = AnthropicAdapter(api_key="sk-ant-synthetic", base_url=url, allow_private=True)
    try:
        await connection_prewarm.prewarm_connection(adapter.base_url, allow_private=True)
        assert len(seen) == 1 and seen[0].startswith("head / http/1.1")
        assert "synthetic" not in seen[0], "the key is not sent before there is a message"
        reply = "".join([t async for t in adapter.stream_chat([ChatMessage(role="user", content="hi")], model="m")])
    finally:
        await close_shared_async_clients()
        server.close()
    assert reply == "ok" and len(seen) == 2
    assert len(connections) == 1


async def test_nothing_is_opened_for_a_local_service_or_without_a_key(monkeypatch):
    server, url, seen, connections = await _provider(OPENAI)
    try:
        await connection_prewarm.prewarm_connection(url + "/v1", allow_private=True)
        monkeypatch.setattr(connection_prewarm, "is_local_or_lan_url", lambda _url: False)
        connection_prewarm.schedule_connection_prewarm(OpenAICompatibleLLMAdapter(api_key="", base_url=url + "/v1"))
        assert not connection_prewarm._tasks
        # A service that cannot be reached is the message's problem to report.
        server.close()
        await connection_prewarm.prewarm_connection("http://127.0.0.1:1/v1", allow_private=True)
    finally:
        server.close()
        await close_shared_async_clients()
    assert not seen and not connections


async def test_prepare_answers_at_once_even_when_the_provider_is_broken(monkeypatch):
    class Broken:
        async def _get_active_llm_adapter(self):
            raise RuntimeError("no provider")

    monkeypatch.setattr("galgame2voice.routers.chat.get_chat_service", lambda: Broken())
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as http:
        resp = await http.post("/api/chat/prepare")
    assert resp.status_code == 200 and resp.json() == {"status": "ok"}
