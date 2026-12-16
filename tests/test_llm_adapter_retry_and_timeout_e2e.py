"""E2E tests for LLM adapter retry, timeout, SSE parsing, and error handling."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any, AsyncIterator
from unittest.mock import patch

import httpx
import pytest

from galgame2voice.adapters.base import (
    ChatMessage,
    StreamIncompleteError,
    StreamTruncatedError,
    should_retry_network_error,
    stream_request_timeout,
)
from galgame2voice.adapters.llm.anthropic_adapter import AnthropicAdapter
from galgame2voice.adapters.llm.openai_adapter import OpenAILLMAdapter
from galgame2voice.utils.error_diagnostics import RateLimitedError


class _FakeStreamResponse:
    """Minimal async streaming response mimicking httpx.Response."""

    def __init__(
        self,
        status_code: int = 200,
        lines: list[str] | None = None,
        text: str = "",
        headers: dict[str, str] | None = None,
        mid_stream_exc: BaseException | None = None,
    ) -> None:
        self.status_code = status_code
        self._lines = lines or []
        self._text = text
        self.headers = httpx.Headers(headers or {"content-type": "text/event-stream"})
        self._mid_stream_exc = mid_stream_exc

    async def aread(self) -> bytes:
        return self._text.encode("utf-8")

    async def aiter_lines(self) -> AsyncIterator[str]:
        for line in self._lines:
            yield line
        if self._mid_stream_exc is not None:
            raise self._mid_stream_exc


class _FakeAsyncClient:
    """Fake httpx.AsyncClient driving scripted stream() responses/exceptions."""

    def __init__(self, script: list[Any]) -> None:
        self._script = list(script)
        self.calls = 0

    @asynccontextmanager
    async def stream(self, method: str, url: str, **kwargs: Any) -> AsyncIterator[_FakeStreamResponse]:
        self.calls += 1
        item = self._script.pop(0)
        if isinstance(item, BaseException):
            raise item
        yield item


def _openai_adapter() -> OpenAILLMAdapter:
    return OpenAILLMAdapter(
        api_key="sk-test-secret-openai-key",
        base_url="https://api.openai.com/v1",
    )


def _anthropic_adapter() -> AnthropicAdapter:
    return AnthropicAdapter(
        api_key="sk-ant-test-secret-key",
        base_url="https://api.anthropic.com",
    )


async def _collect(agen: AsyncIterator[str]) -> list[str]:
    return [tok async for tok in agen]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "expected_exc"),
    [
        (401, ValueError),
        (403, ValueError),
        (404, RuntimeError),
    ],
)
async def test_openai_non_retryable_client_errors_fail_immediately(
    status_code: int,
    expected_exc: type[Exception],
) -> None:
    client = _FakeAsyncClient(
        [
            _FakeStreamResponse(status_code=status_code, text=f"client error {status_code}"),
            _FakeStreamResponse(status_code=200, lines=['data: {"choices":[{"delta":{"content":"ok"}}]}', "data: [DONE]"]),
        ]
    )
    adapter = _openai_adapter()
    with (
        patch("galgame2voice.adapters.base.assert_safe_llm_url", return_value=None),
        patch("galgame2voice.adapters.llm.openai_adapter.get_llm_http_client", return_value=client),
    ):
        with pytest.raises(expected_exc, match=str(status_code)):
            await _collect(
                adapter.stream_chat(
                    [ChatMessage(role="user", content="hi")],
                    model="gpt-4o",
                    max_retries=2,
                    retry_base_delay=0.001,
                )
            )
    assert client.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [429, 500, 502, 503, 529])
async def test_openai_transient_status_retries_then_succeeds(status_code: int) -> None:
    client = _FakeAsyncClient(
        [
            _FakeStreamResponse(status_code=status_code, text=f"transient {status_code}"),
            _FakeStreamResponse(
                status_code=200,
                lines=[
                    'data: {"choices":[{"delta":{"content":"hello"}}]}',
                    'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}',
                    "data: [DONE]",
                ],
            ),
        ]
    )
    adapter = _openai_adapter()
    with (
        patch("galgame2voice.adapters.base.assert_safe_llm_url", return_value=None),
        patch("galgame2voice.adapters.llm.openai_adapter.get_llm_http_client", return_value=client),
    ):
        tokens = await _collect(
            adapter.stream_chat(
                [ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                max_retries=2,
                retry_base_delay=0.001,
            )
        )
    assert tokens == ["hello"]
    assert client.calls == 2


@pytest.mark.asyncio
async def test_anthropic_429_and_529_retry_then_exhaust() -> None:
    client = _FakeAsyncClient(
        [
            _FakeStreamResponse(status_code=529, text="overloaded"),
            _FakeStreamResponse(status_code=429, text="rate limited"),
        ]
    )
    adapter = _anthropic_adapter()
    with (
        patch("galgame2voice.adapters.base.assert_safe_llm_url", return_value=None),
        patch("galgame2voice.adapters.llm.anthropic_adapter.get_llm_http_client", return_value=client),
    ):
        with pytest.raises(RateLimitedError):
            await _collect(
                adapter.stream_chat(
                    [ChatMessage(role="user", content="hi")],
                    model="claude-3-5-sonnet-20241022",
                    max_retries=1,
                    retry_base_delay=0.001,
                )
            )
    assert client.calls == 2


@pytest.mark.asyncio
async def test_connect_timeout_retried_but_read_timeout_not_retried() -> None:
    assert should_retry_network_error(httpx.ConnectTimeout("connect")) is True
    assert should_retry_network_error(httpx.ReadTimeout("read")) is False

    timeout_cfg = stream_request_timeout()
    assert timeout_cfg.connect == 10.0
    assert timeout_cfg.read == 110.0

    # ConnectTimeout is retried
    connect_client = _FakeAsyncClient(
        [
            httpx.ConnectTimeout("connect timed out"),
            _FakeStreamResponse(
                status_code=200,
                lines=['data: {"choices":[{"delta":{"content":"recovered"}}]}', "data: [DONE]"],
            ),
        ]
    )
    adapter = _openai_adapter()
    with (
        patch("galgame2voice.adapters.base.assert_safe_llm_url", return_value=None),
        patch("galgame2voice.adapters.llm.openai_adapter.get_llm_http_client", return_value=connect_client),
    ):
        tokens = await _collect(
            adapter.stream_chat(
                [ChatMessage(role="user", content="hi")],
                model="gpt-4o",
                max_retries=1,
                retry_base_delay=0.001,
            )
        )
    assert tokens == ["recovered"]
    assert connect_client.calls == 2

    # ReadTimeout is NOT retried
    read_client = _FakeAsyncClient(
        [
            httpx.ReadTimeout("read timed out"),
            _FakeStreamResponse(status_code=200, lines=['data: {"choices":[{"delta":{"content":"never"}}]}', "data: [DONE]"]),
        ]
    )
    with (
        patch("galgame2voice.adapters.base.assert_safe_llm_url", return_value=None),
        patch("galgame2voice.adapters.llm.openai_adapter.get_llm_http_client", return_value=read_client),
    ):
        with pytest.raises(RuntimeError, match="read timed out"):
            await _collect(
                adapter.stream_chat(
                    [ChatMessage(role="user", content="hi")],
                    model="gpt-4o",
                    max_retries=2,
                    retry_base_delay=0.001,
                )
            )
    assert read_client.calls == 1


@pytest.mark.asyncio
async def test_openai_malformed_sse_frames_are_ignored_safely() -> None:
    client = _FakeAsyncClient(
        [
            _FakeStreamResponse(
                status_code=200,
                lines=[
                    ": keep-alive comment",
                    "data: {not-valid-json",
                    'data: {"choices":[]}',
                    'data: {"choices":[{"delta":{"content":"valid"}}]}',
                    "data: [DONE]",
                ],
            )
        ]
    )
    adapter = _openai_adapter()
    with (
        patch("galgame2voice.adapters.base.assert_safe_llm_url", return_value=None),
        patch("galgame2voice.adapters.llm.openai_adapter.get_llm_http_client", return_value=client),
    ):
        tokens = await _collect(
            adapter.stream_chat([ChatMessage(role="user", content="hi")], model="gpt-4o", max_retries=0)
        )
    assert tokens == ["valid"]


@pytest.mark.asyncio
async def test_mid_stream_disconnect_raises_stream_incomplete_or_runtime_error() -> None:
    # Truncated SSE without [DONE] raises StreamIncompleteError
    truncated_client = _FakeAsyncClient(
        [
            _FakeStreamResponse(
                status_code=200,
                lines=['data: {"choices":[{"delta":{"content":"partial"}}]}'],
            )
        ]
    )
    adapter = _openai_adapter()
    with (
        patch("galgame2voice.adapters.base.assert_safe_llm_url", return_value=None),
        patch("galgame2voice.adapters.llm.openai_adapter.get_llm_http_client", return_value=truncated_client),
    ):
        with pytest.raises(StreamIncompleteError):
            await _collect(
                adapter.stream_chat([ChatMessage(role="user", content="hi")], model="gpt-4o", max_retries=1)
            )

    # Mid-stream socket reset after yielding a token does NOT retry
    reset_client = _FakeAsyncClient(
        [
            _FakeStreamResponse(
                status_code=200,
                lines=['data: {"choices":[{"delta":{"content":"partial"}}]}'],
                mid_stream_exc=httpx.RemoteProtocolError("peer closed connection"),
            ),
            _FakeStreamResponse(status_code=200, lines=['data: {"choices":[{"delta":{"content":"retry"}}]}', "data: [DONE]"]),
        ]
    )
    with (
        patch("galgame2voice.adapters.base.assert_safe_llm_url", return_value=None),
        patch("galgame2voice.adapters.llm.openai_adapter.get_llm_http_client", return_value=reset_client),
    ):
        with pytest.raises(RuntimeError, match="peer closed connection"):
            await _collect(
                adapter.stream_chat(
                    [ChatMessage(role="user", content="hi")],
                    model="gpt-4o",
                    max_retries=2,
                    retry_base_delay=0.001,
                )
            )
    assert reset_client.calls == 1


@pytest.mark.asyncio
async def test_context_length_exceeded_raises_stream_truncated_error() -> None:
    client = _FakeAsyncClient(
        [
            _FakeStreamResponse(
                status_code=200,
                lines=[
                    'data: {"choices":[{"delta":{"content":"cut off"}}]}',
                    'data: {"choices":[{"delta":{},"finish_reason":"length"}]}',
                    "data: [DONE]",
                ],
            )
        ]
    )
    adapter = _openai_adapter()
    with (
        patch("galgame2voice.adapters.base.assert_safe_llm_url", return_value=None),
        patch("galgame2voice.adapters.llm.openai_adapter.get_llm_http_client", return_value=client),
    ):
        with pytest.raises(StreamTruncatedError) as exc_info:
            await _collect(
                adapter.stream_chat([ChatMessage(role="user", content="hi")], model="gpt-4o", max_retries=0)
            )
    assert exc_info.value.stopped_on_length is True
