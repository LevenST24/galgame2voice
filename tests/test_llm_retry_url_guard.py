"""Retries must recheck the address without contacting any external service."""

import email.utils
import socket
import time
import weakref
from unittest.mock import patch

import httpx
import pytest

from galgame2voice.adapters.base import (
    ChatMessage,
    TRANSIENT_STATUS_CODES,
    calculate_backoff_delay,
    parse_retry_after,
)
from galgame2voice.adapters.llm import anthropic_adapter, openai_adapter
from galgame2voice.adapters.llm.anthropic_adapter import AnthropicAdapter
from galgame2voice.adapters.llm.openai_adapter import OpenAICompatibleLLMAdapter
from galgame2voice.security import url_guard
from galgame2voice.utils import http_client


# Chat turns stream; only the Anthropic connection test still makes a non-streaming call.
@pytest.mark.parametrize(('kind', 'stream'), [('openai', True), ('anthropic', False), ('anthropic', True)])
@pytest.mark.parametrize('failure', ['status', 'connection'])
@pytest.mark.parametrize('mode', ['blocked', 'allow_private', 'public'])
async def test_retry_rechecks_dns_before_sending(monkeypatch, kind, stream, failure, mode):
    module = openai_adapter if kind == 'openai' else anthropic_adapter
    adapter_cls = module.OpenAICompatibleLLMAdapter if kind == 'openai' else module.AnthropicAdapter
    allow_private = mode == 'allow_private'
    addresses = ['1.1.1.1', '127.0.0.1' if mode == 'blocked' else '1.1.1.1']
    resolutions, calls, clients, responses = [], [], [], []
    url_guard.clear_dns_cache()

    def resolve(host, port, **kwargs):
        assert host == 'retry-guard.invalidhost'
        address = addresses[min(len(resolutions), len(addresses) - 1)]
        resolutions.append(address)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, '', (address, port))]

    def handle(request):
        calls.append(request)
        if len(calls) == 1:
            if failure == 'connection':
                raise httpx.ConnectError('synthetic failure', request=request)
            resp = httpx.Response(503, text='synthetic temporary error', request=request)
        elif stream:
            data = ('data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
                    if kind == 'openai' else 'data: {"type":"content_block_delta","delta":{"text":"ok"}}\n\n')
            resp = httpx.Response(200, text=data + 'data: [DONE]\n\n', request=request)
        else:
            resp = httpx.Response(200, json={'content': [{'type': 'text', 'text': 'ok'}]}, request=request)
        responses.append(resp)
        return resp

    def create_client(**kwargs):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handle), trust_env=False)
        clients.append(client)
        return client

    monkeypatch.setattr(url_guard.socket, 'getaddrinfo', resolve)
    monkeypatch.setattr(module, 'create_async_client', create_client)
    adapter = adapter_cls(api_key='synthetic-key', base_url='https://retry-guard.invalidhost/v1', allow_private=allow_private)
    messages = [ChatMessage(role='user', content='synthetic input')]

    async def run():
        if stream:
            return ''.join([part async for part in adapter.stream_chat(messages, model='fake', max_retries=1, base_delay=0)])
        return (await adapter.chat(messages, model='fake', max_retries=1, base_delay=0)).content

    try:
        if mode == 'blocked':
            with pytest.raises(PermissionError, match='SSRF'):
                await run()
            assert resolutions == addresses
            assert len(calls) == 1, 'a retry must not be sent after DNS resolves to loopback'
        else:
            assert await run() == 'ok'
            assert len(calls) == 2
            assert resolutions == ([] if allow_private else addresses)
        assert all(resp.is_closed for resp in responses)
    finally:
        url_guard.clear_dns_cache()
        for client in clients:
            if not client.is_closed:
                await client.aclose()


_ORIG_HTTPX_ASYNC_CLIENT = httpx.AsyncClient
_ERROR_BODIES = {
    429: b'{"error": {"message": "Rate limit exceeded (429)", "type": "rate_limit"}}',
    401: b'{"error": {"message": "Invalid authentication credentials (401/403)", "type": "auth_error"}}',
}


class _FailThenStream(httpx.AsyncBaseTransport):
    """Answers the given error statuses in turn, then one successful SSE stream."""

    def __init__(self, failure_statuses, success_content):
        self.failure_statuses = list(failure_statuses)
        self.success_content = success_content
        self.attempt_count = 0

    async def handle_async_request(self, request):
        self.attempt_count += 1
        if self.failure_statuses:
            status = self.failure_statuses.pop(0)
            headers = {"retry-after": "0.01"} if status == 429 else {}
            return httpx.Response(status, headers=headers, content=_ERROR_BODIES[status], request=request)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=self.success_content.encode(), request=request)


async def _stream_through(adapter, failure_statuses, success_content="", **stream_kwargs):
    """Stream one reply over a transport that fails first; returns (tokens or exception, attempt count)."""
    transport = _FailThenStream(failure_statuses, success_content)

    def _client_factory(*args, **kwargs):
        return _ORIG_HTTPX_ASYNC_CLIENT(transport=transport, **{k: v for k, v in kwargs.items() if k != "transport"})

    # Adapters reuse one shared client per event loop; an empty cache makes this scenario build its own on this transport.
    with patch("httpx.AsyncClient", _client_factory), patch.object(http_client, "_shared_clients_by_loop", weakref.WeakKeyDictionary()):
        try:
            result = [t async for t in adapter.stream_chat([ChatMessage(role="user", content="hello")], **stream_kwargs)]
        except ValueError as exc:
            result = exc
    return result, transport.attempt_count


_OPENAI_SSE = (
    'data: {"choices":[{"delta":{"content":"\\u4f60\\u597d"}}]}\n\n'
    'data: {"choices":[{"delta":{"content":"\\uff0c\\u590f\\u76ee"}}]}\n\n'
    'data: [DONE]\n\n'
)
_ANTHROPIC_SSE = (
    'data: {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Claude"}}\n\n'
    'data: {"type": "content_block_delta", "delta": {"type": "text_delta", "text": " Response"}}\n\n'
    'data: {"type": "message_delta", "delta": {"stop_reason": "end_turn"}}\n\n'
    'data: {"type": "message_stop"}\n\n'
)


def _openai(api_key="sk-test-valid-key-12345", max_retries=3):
    return OpenAICompatibleLLMAdapter(api_key=api_key, base_url="https://api.openai.com/v1", max_retries=max_retries, base_delay=0.01)


@pytest.mark.parametrize(("adapter", "failures", "body", "kwargs", "expected", "attempts"), [
    pytest.param(lambda: _openai(max_retries=3), [429, 429], _OPENAI_SSE, {"model": "gpt-4o", "base_delay": 0.01},
                 ["你好", "，夏目"], 3, id="openai_429_recovers"),
    pytest.param(lambda: _openai(api_key="sk-invalid-key-9999", max_retries=5), [401, 401, 401], "", {"model": "gpt-4o"},
                 "Authentication error", 1, id="openai_401_fails_fast"),
    pytest.param(lambda: AnthropicAdapter(api_key="sk-ant-test-key-12345", max_retries=2, base_delay=0.01), [429], _ANTHROPIC_SSE,
                 {"base_delay": 0.01}, ["Claude", " Response"], 2, id="anthropic_429_recovers"),
    pytest.param(lambda: AnthropicAdapter(api_key="sk-ant-test-key-12345", max_retries=2, base_delay=0.01), [401], "", {},
                 "auth failed|authentication failed", 1, id="anthropic_401_fails_fast"),
])
async def test_stream_chat_retries_429_before_yielding_and_fails_fast_on_401(adapter, failures, body, kwargs, expected, attempts):
    result, attempt_count = await _stream_through(adapter(), failures, body, **kwargs)
    if isinstance(expected, list):
        assert result == expected
    else:
        assert isinstance(result, ValueError)
        with pytest.raises(ValueError, match=expected):
            raise result
    assert attempt_count == attempts


async def test_stream_chat_early_disconnect_retries_successfully():
    attempt_count = 0

    class MockStreamResponse:
        status_code = 200
        headers = {}

        async def aiter_lines(self):
            nonlocal attempt_count
            attempt_count += 1
            if attempt_count == 1:
                raise httpx.RemoteProtocolError("Server disconnected before first byte")
            yield 'data: {"choices": [{"delta": {"content": "RecoveredStream"}}]}'
            yield 'data: [DONE]'

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    with patch("httpx.AsyncClient.stream", return_value=MockStreamResponse()):
        tokens = [t async for t in _openai(api_key="sk-test").stream_chat(
            [ChatMessage(role="user", content="hello")], model="gpt-4o", max_retries=2, base_delay=0.01)]
    assert "".join(tokens) == "RecoveredStream"
    assert attempt_count == 2


def test_transient_status_codes_and_retry_after_parsing():
    assert {408, 429, 500, 502, 503, 504, 529} <= set(TRANSIENT_STATUS_CODES)
    assert parse_retry_after({"retry-after": "5"}) == 5.0
    assert parse_retry_after({"Retry-After": "2.5"}) == 2.5
    for headers in (None, {}, {"retry-after": "invalid_val"}):
        assert parse_retry_after(headers) is None
    val = parse_retry_after({"retry-after": email.utils.formatdate(time.time() + 120, usegmt=True)})
    assert val is not None and 110.0 < val < 130.0


def test_calculate_backoff_delay_exponential_jitter_retry_after_and_ceiling():
    for attempt in range(5):
        delay = calculate_backoff_delay(attempt, base_delay=0.1, jitter_min=0.05, jitter_max=0.15)
        assert 0.1 * (2 ** attempt) + 0.05 <= delay <= 0.1 * (2 ** attempt) + 0.15
    assert 15.1 <= calculate_backoff_delay(0, base_delay=1.0, retry_after=15.0, jitter_min=0.1, jitter_max=0.4) <= 15.4
    assert calculate_backoff_delay(20, base_delay=10.0, retry_after=120.0, max_delay=60.0) <= 60.0
