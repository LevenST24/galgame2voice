"""A 429 that asks for a long wait is reported at once, before the page stops waiting for the reply."""

import re
from pathlib import Path

import httpx
import pytest

from galgame2voice.adapters.base import ChatMessage, bind_stream_progress_hook, reset_stream_progress_hook
from galgame2voice.adapters.llm import anthropic_adapter, openai_adapter
from galgame2voice.security import url_guard
from galgame2voice.utils.error_diagnostics import chat_error_payload

OPENAI_429 = '{"error":{"message":"Rate limit reached for requests","type":"requests","code":"rate_limit_exceeded"}}'
ANTHROPIC_429 = (
    '{"type":"error","error":{"type":"rate_limit_error",'
    '"message":"This request would exceed the rate limit for your organization"}}'
)
OPENAI_STREAM_OK = 'data: {"choices":[{"delta":{"content":"嗯"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
ANTHROPIC_STREAM_OK = (
    'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,'
    '"delta":{"type":"text_delta","text":"嗯"}}\n\n'
    'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n'
    'event: message_stop\ndata: {"type":"message_stop"}\n\n'
)
PAGE_IDLE_MS = int(
    re.search(r"idleTimeoutMs = (\d+)", Path("frontend/src/ai.js").read_text(encoding="utf-8")).group(1)
)

ADAPTERS = [
    pytest.param(openai_adapter, openai_adapter.OpenAICompatibleLLMAdapter, OPENAI_429, OPENAI_STREAM_OK, None, id="openai"),
    pytest.param(anthropic_adapter, anthropic_adapter.AnthropicAdapter, ANTHROPIC_429, ANTHROPIC_STREAM_OK, "anthropic", id="anthropic"),
]


async def _run(monkeypatch, module, cls, responses, **kwargs):
    calls, slept = [], []

    def handle(request):
        calls.append(request)
        status, text, headers = responses[min(len(calls), len(responses)) - 1]
        return httpx.Response(status, text=text, headers=headers, request=request)

    async def allow(*args, **kw):
        return None

    async def fake_sleep(delay, *args, **kw):
        slept.append(delay)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(url_guard, "assert_llm_url_safe", allow)
    monkeypatch.setattr(module, "get_shared_async_client", lambda factory=None, **k: client)
    monkeypatch.setattr(module.asyncio, "sleep", fake_sleep)
    adapter = cls(api_key="sk-test", base_url="https://api.example.com/v1")
    out, error = [], None
    try:
        async for token in adapter.stream_chat([ChatMessage(role="user", content="你好")], model="m", **kwargs):
            out.append(token)
    except Exception as exc:  # noqa: BLE001 - the test inspects whatever the adapter raises
        error = exc
    finally:
        await client.aclose()
    return "".join(out), error, calls, slept


@pytest.mark.parametrize("module,cls,body,ok,provider", ADAPTERS)
async def test_long_retry_after_is_reported_before_the_page_gives_up(monkeypatch, module, cls, body, ok, provider):
    reply, error, calls, slept = await _run(
        monkeypatch, module, cls, [(429, body, {"retry-after": "60"})]
    )

    assert reply == ""
    assert sum(slept) * 1000 < PAGE_IDLE_MS
    assert len(calls) == 1
    payload = chat_error_payload(error, provider_id=provider, api_key_configured=True)
    assert payload["diagnostic_code"].endswith("RATE_LIMIT")
    assert payload["retryable"] is True
    assert "约 60 秒后重试" in payload["error"]


@pytest.mark.parametrize("module,cls,body,ok,provider", ADAPTERS)
async def test_short_retry_after_still_retries(monkeypatch, module, cls, body, ok, provider):
    stream = {"content-type": "text/event-stream"}
    reply, error, calls, slept = await _run(
        monkeypatch, module, cls, [(429, body, {"retry-after": "2"}), (200, ok, stream)]
    )

    assert error is None
    assert reply == "嗯"
    assert len(calls) == 2
    assert 2 <= sum(slept) < 3


@pytest.mark.parametrize("module,cls,body,ok,provider", ADAPTERS)
async def test_many_short_waits_stop_before_the_page_gives_up(monkeypatch, module, cls, body, ok, provider):
    reply, error, calls, slept = await _run(
        monkeypatch, module, cls, [(429, body, {"retry-after": "15"})], max_retries=10
    )

    assert reply == ""
    assert sum(slept) * 1000 < PAGE_IDLE_MS
    payload = chat_error_payload(error, provider_id=provider, api_key_configured=True)
    assert payload["diagnostic_code"].endswith("RATE_LIMIT")
    assert "约 15 秒后重试" in payload["error"]


@pytest.mark.parametrize("module,cls,body,ok,provider", ADAPTERS)
async def test_a_retry_wait_is_reported_to_the_page(monkeypatch, module, cls, body, ok, provider):
    stages = []
    token = bind_stream_progress_hook(stages.append)
    try:
        reply, error, calls, _ = await _run(
            monkeypatch, module, cls, [(429, body, {"retry-after": "15"}), (200, ok, {"content-type": "text/event-stream"})]
        )
    finally:
        reset_stream_progress_hook(token)

    assert (reply, error, len(calls)) == ("嗯", None, 2)
    assert stages == ["retrying"]
