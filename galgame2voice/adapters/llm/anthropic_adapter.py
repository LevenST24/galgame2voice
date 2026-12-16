"""
Anthropic Claude Native LLM Adapter for galgame2voice.
Implements native Anthropic /v1/messages API with x-api-key headers,
system parameter separation, content_block_delta streaming, and exponential backoff retry.
"""

import asyncio as asyncio
import contextlib
import logging
import time
from typing import Any, AsyncGenerator, AsyncIterator

from galgame2voice.adapters.base import (
    BaseLLMAdapter,
    ChatMessage,
    LLMResponse,
    TestResult,
    configured_reasoning_effort,
    get_llm_http_client,
    iter_text_lines,
    post_json_with_retry,
    stream_llm_with_retry,
    stream_request_timeout,
)
from galgame2voice.adapters.llm.anthropic_helpers import (
    _ANTHROPIC_CHAT_RETRY_POLICY,
    _ANTHROPIC_STREAM_RETRY_POLICY,
    _SKIP_PAYLOAD_KEYS as _SKIP_PAYLOAD_KEYS,
    _THINKING_OFF_BY_PREFIX as _THINKING_OFF_BY_PREFIX,
    _extract_content_text,
    _normalize_anthropic_messages as _normalize_anthropic_messages,
    build_anthropic_headers,
    build_messages_url,
    build_test_connection_error,
    consume_sse_stream,
    extract_finish_reason,
    parse_non_stream_json_reply,
    post_client_override,
    prepare_anthropic_payload,
)
from galgame2voice.utils.http_client import create_async_client, get_shared_async_client
from galgame2voice.utils.logger import sanitize_error_detail

logger = logging.getLogger("galgame2voice.adapters.llm.anthropic")


class AnthropicAdapter(BaseLLMAdapter):
    """
    Adapter for Anthropic Claude native /v1/messages API.
    """

    DEFAULT_BASE_URL = "https://api.anthropic.com/v1"
    DEFAULT_MODEL = "claude-sonnet-5-5"
    ANTHROPIC_VERSION = "2023-06-01"

    def __init__(
        self,
        api_key: str = "",
        base_url: str | None = None,
        default_model: str = DEFAULT_MODEL,
        custom_headers: dict[str, Any] | None = None,
        **kwargs: Any,
    ):
        raw_url = base_url or self.DEFAULT_BASE_URL
        super().__init__(
            api_key=api_key,
            base_url=raw_url.rstrip("/"),
            default_model=default_model,
            custom_headers=custom_headers,
            **kwargs,
        )
        # BaseLLMAdapter stores extra kwargs in extra_config; set these explicitly.
        self.default_model = default_model
        self.custom_headers = custom_headers or {}
        self.last_finish_reason: str | None = None

    def _messages_url(self) -> str:
        """Returns the /v1/messages endpoint for the configured base URL."""
        return build_messages_url(self.base_url)

    def _record_finish_reason(self, chunk: dict[str, Any]) -> str | None:
        reason = extract_finish_reason(chunk)
        if reason:
            self.last_finish_reason = reason
        return reason

    def _parse_non_stream_json_reply(self, data: Any, body: str, status_code: int) -> tuple[str | None, str | None]:
        content, reason = parse_non_stream_json_reply(data, body, status_code)
        if reason:
            self.last_finish_reason = reason
        return content, reason

    async def _consume_sse_stream(
        self,
        lines_iter: AsyncIterator[str],
    ) -> AsyncGenerator[str, None]:
        def _on_finish_reason(reason: str) -> None:
            self.last_finish_reason = reason

        async for token in consume_sse_stream(lines_iter, on_finish_reason=_on_finish_reason):
            yield token

    def _get_headers(self) -> dict[str, str]:
        return build_anthropic_headers(self.api_key, self.ANTHROPIC_VERSION, self.custom_headers)

    def _prepare_anthropic_payload(self, messages: list[ChatMessage], model: str | None = None, temperature: float | None = None, max_tokens: int = 1024, stream: bool = False, **kwargs: Any) -> dict[str, Any]:
        """Separates system prompt and formats messages for Anthropic API."""
        return prepare_anthropic_payload(
            messages, default_model=self.default_model, default_reasoning_effort=self.reasoning_effort,
            model=model, max_tokens=max_tokens, stream=stream, **kwargs,
        )

    def _resolve_client_override(self, kwargs: dict[str, Any]) -> Any:
        return kwargs.get("client_override") or getattr(self, "mock_server", None) or getattr(self, "client_override", None)

    async def _post_client_override(self, client_override: Any, url: str, payload: dict[str, Any], headers: dict[str, str], max_retries: int, base_delay: float, *, status_template: str) -> Any:
        return await post_client_override(
            client_override, url, payload, headers, max_retries, base_delay, status_template=status_template,
        )

    async def chat(
        self,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        """
        Executes non-streaming chat completion via Anthropic /messages endpoint with exponential retries.
        Only test_connection() calls this; chat turns go through stream_chat().
        """
        self.last_finish_reason = None
        self._validate_credentials()
        url = self._messages_url()
        payload = self._prepare_anthropic_payload(
            messages, model=model, temperature=temperature, stream=False, **kwargs
        )
        headers = self._get_headers()
        timeout_s = float(kwargs.get("timeout_s", self.extra_config.get("timeout_s", 60.0)))
        client_override = self._resolve_client_override(kwargs)
        max_retries, base_delay = self._resolve_retry_config(
            kwargs,
            default_base_delay=0.01 if client_override else 1.0,
        )

        if client_override:
            resp = await self._post_client_override(
                client_override,
                url,
                payload,
                headers,
                max_retries,
                base_delay,
                status_template="Anthropic API returned {status}: {body}",
            )
            data = resp.json()
            self._record_finish_reason(data)
            return LLMResponse(content=_extract_content_text(data), usage=None)

        resp = await post_json_with_retry(
            url=url,
            payload=payload,
            headers=headers,
            timeout=timeout_s,
            allow_private=self._allow_private,
            max_retries=max_retries,
            base_delay=base_delay,
            get_client=lambda: get_llm_http_client(
                url, get_shared=get_shared_async_client, factory=create_async_client
            ),
            policy=_ANTHROPIC_CHAT_RETRY_POLICY,
            log=logger,
        )
        data = resp.json()
        self._record_finish_reason(data)
        return LLMResponse(content=_extract_content_text(data), usage=None)

    async def stream_chat(
        self,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[str, None]:
        """Streams token chunks from Anthropic SSE /messages stream with connection resilience."""
        self.last_finish_reason = None
        self._validate_credentials()
        url = self._messages_url()
        payload = self._prepare_anthropic_payload(
            messages, model=model, temperature=temperature, stream=True, **kwargs
        )
        headers = self._get_headers()
        headers["Accept"] = "text/event-stream"
        timeout_s = self.extra_config.get("timeout_s", kwargs.get("timeout_s"))
        timeout = stream_request_timeout(None if timeout_s is None else float(timeout_s))
        client_override = self._resolve_client_override(kwargs)
        max_retries, base_delay = self._resolve_retry_config(
            kwargs,
            default_base_delay=0.01 if client_override else 1.0,
        )

        if client_override:
            resp = await self._post_client_override(
                client_override,
                url,
                payload,
                headers,
                max_retries,
                base_delay,
                status_template="Anthropic API returned status {status}: {body}",
            )
            async for token in self._consume_sse_stream(iter_text_lines(resp.text)):
                yield token
            return

        token_stream = stream_llm_with_retry(
            url=url,
            payload=payload,
            headers=headers,
            timeout=timeout,
            allow_private=self._allow_private,
            max_retries=max_retries,
            base_delay=base_delay,
            get_client=lambda: get_llm_http_client(
                url, get_shared=get_shared_async_client, factory=create_async_client
            ),
            parse_json_reply=self._parse_non_stream_json_reply,
            consume_sse=self._consume_sse_stream,
            policy=_ANTHROPIC_STREAM_RETRY_POLICY,
            log=logger,
        )
        async with contextlib.aclosing(token_stream):
            async for token in token_stream:
                yield token

    async def list_models(self) -> list[str]:
        """Returns known Anthropic Claude models."""
        return [
            "claude-sonnet-5-5",
            "claude-haiku-5-5",
            "claude-opus-5-5",
        ]

    async def test_connection(self, model: str | None = None) -> TestResult:
        """Tests Anthropic API credentials with a minimal prompt."""
        if not self.api_key:
            return build_test_connection_error(
                raw_error="Authentication failed: API key is not configured",
                message="Authentication failed: Invalid API key",
                status_code=None,
                api_key_configured=False,
            )
        tested_model = model or self.default_model
        t0 = time.time()
        try:
            resp = await self.chat(
                messages=[ChatMessage(role="user", content="Hi")],
                model=tested_model,
                max_tokens=64,
                reasoning_effort="none" if configured_reasoning_effort(self) else None,
                timeout_s=10.0,
                max_retries=0,
            )
            latency = (time.time() - t0) * 1000
            # The list is a fixed sample, but the reply just came from the tested model, so it exists.
            models = await self.list_models()
            if tested_model and tested_model not in models:
                models = [tested_model, *models]
            return TestResult(
                success=True,
                message=f"Anthropic connection successful. Response: {resp.content[:30]}...",
                latency_ms=latency,
                models=models,
            )
        except Exception as exc:
            latency = (time.time() - t0) * 1000
            exc_status = getattr(exc, "status_code", None)
            sanitized_exc = sanitize_error_detail(exc)
            result = build_test_connection_error(
                raw_error=exc,
                message=f"Anthropic connection failed: {sanitized_exc}",
                status_code=exc_status,
                api_key_configured=bool(self.api_key),
                latency_ms=latency,
            )
            resolved_status = exc_status if exc_status is not None else result.status_code
            logger.warning(
                "Anthropic connectivity check failed (status=%s): %s",
                resolved_status,
                sanitized_exc,
            )
            return result
