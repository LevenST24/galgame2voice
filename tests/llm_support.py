"""The real app talking to a model provider that lives in the test: only the network is faked."""

import json
from types import SimpleNamespace

import httpx
import pytest

from galgame2voice.adapters import base
from galgame2voice.adapters.base import ChatMessage
from galgame2voice.adapters.llm import anthropic_adapter, ollama_native, openai_adapter
from galgame2voice.database.session import init_db
from galgame2voice.main import create_app

RELAY = "https://relay.example.com/v1"
HI = [ChatMessage(role="user", content="你好")]
REPLY = '{"lines":[{"zh":"你好呀","ja":"こんにちは"}]}'
SSE = {"content-type": "text/event-stream"}
PAGE = httpx.Response(200, text="<!doctype html><html>Console</html>", headers={"content-type": "text/html; charset=x"})


def sse(kind, *texts, finish=None, end=True):
    """A stream in the framing of ``openai`` or ``anthropic``: texts, a finish reason, the end marker."""
    if kind == "openai":
        chunks = [{"choices": [{"delta": {"content": text}}]} for text in texts]
        chunks += [{"choices": [{"delta": {}, "finish_reason": finish}]}] if finish else []
        last = "data: [DONE]\n\n"
    else:
        chunks = [{"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}} for text in texts]
        chunks += [{"type": "message_delta", "delta": {"stop_reason": finish}}] if finish else []
        last = 'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    body = "".join(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n" for chunk in chunks)
    return httpx.Response(200, text=body + (last if end else ""), headers=SSE)


class Upstream:
    """Gives the prepared answers in turn, repeats the last one, and keeps what was asked."""

    def __init__(self):
        self.requests, self.answers, self.responses = [], [], []

    def answer(self, *answers):
        self.requests.clear()
        self.answers = list(answers)

    async def __call__(self, request):
        self.requests.append(request)
        answer = self.answers[min(len(self.requests), len(self.answers)) - 1]
        answer = answer(request) if callable(answer) else answer
        if isinstance(answer, Exception):
            raise answer
        response = httpx.Response(
            answer.status_code, headers=answer.headers, content=answer.content, request=request,
        )
        self.responses.append(response)
        return response

    @property
    def sent(self):
        return [json.loads(request.content or b"{}") for request in self.requests]


@pytest.fixture
def slept(monkeypatch):
    """The waits before a retry, which are skipped."""
    waits = []

    async def sleep(delay):
        waits.append(delay)

    monkeypatch.setattr(base, "asyncio", SimpleNamespace(sleep=sleep))
    return waits


@pytest.fixture
def upstream(monkeypatch, slept):
    server = Upstream()
    ollama_native.forget_probed_servers()

    def create_client(**_kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(server), trust_env=False)

    for module in (openai_adapter, anthropic_adapter):
        monkeypatch.setattr(module, "create_async_client", create_client)
    return server


@pytest.fixture
async def app(isolate_test_database):
    await init_db(isolate_test_database)
    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        yield client


async def save_active(app, provider_id="custom", base_url=RELAY, **fields):
    body = {"id": provider_id, "api_base_url": base_url, "api_key": "sk-saved-secret-123456", "is_active": True}
    response = await app.post("/api/providers", json={**body, **fields})
    assert response.status_code == 200, response.text


async def chat(app, **fields):
    """Sends a message the way the page does; returns the events as (name, data)."""
    response = await app.post("/api/chat/stream", json={"prompt": "你好", "session_id": "s", **fields})
    assert response.status_code == 200, response.text
    blocks = [block.split("\ndata: ", 1) for block in response.text.split("\n\n") if block.startswith("event: ")]
    return [(name.removeprefix("event: "), json.loads(data)) for name, data in blocks]


def only(events, name):
    return [data for event, data in events if event == name]
