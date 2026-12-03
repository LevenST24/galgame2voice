"""
Anthropic Claude Native LLM Adapter for galgame2voice.
Implements native Anthropic /v1/messages API with x-api-key headers,
system parameter separation, content_block_delta streaming, and exponential backoff retry.
"""

import asyncio
import logging
import time
from typing import Any, AsyncGenerator, AsyncIterator

from galgame2voice.adapters.base import (
    BaseLLMAdapter,
    ChatMessage,
    LLMResponse,
    MissingApiKeyError,
    TestResult,
    TRANSIENT_STATUS_CODES,
    TRANSIENT_NETWORK_EXCEPTIONS,
    should_retry_network_error,
    stream_request_timeout,
    configured_reasoning_effort,
    parse_retry_after,
    retry_wait_outlasts_page,
    calculate_backoff_delay,
    parse_sse_lines,
    aclose_stream_context,
    validate_stream_completion,
    is_html_response,
    is_json_response,
)
from galgame2voice.utils.error_diagnostics import RateLimitedError, WebpageEndpointError
from galgame2voice.utils.logger import sanitize_error_detail
from galgame2voice.utils.http_client import create_async_client, get_shared_async_client, is_local_or_lan_url

logger = logging.getLogger("galgame2voice.adapters.llm.anthropic")

_THINKING_OFF_BY_PREFIX = {
    "claude-sonnet-5-5": "between_tools",
    "claude-haiku-5-5": "disabled",
}
_SKIP_PAYLOAD_KEYS = (
    "reasoning_effort", "top_p", "top_k", "frequency_penalty", "presence_penalty",
    "client_override", "custom_headers", "timeout_s", "max_retries", "base_delay",
)


def _extract_content_text(data: dict[str, Any]) -> str:
    """Concatenates text blocks from an Anthropic messages response."""
    return "".join(
        block.get("text", "")
        for block in data.get("content", [])
        if block.get("type") == "text"
    )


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
        """Returns the /v1/messages endpoint for the configured base URL.

        Anthropic-compatible services (DeepSeek, Kimi, Zhipu and others) publish their
        base URL the way the official SDK takes it, without /v1, and the SDK adds
        /v1/messages itself. Pasting that URL here must not end in a 404 on /messages.
        """
        url = self.base_url.rstrip("/")
        if url.endswith("/messages"):
            return url
        if not url.endswith("/v1"):
            url = f"{url}/v1"
        return f"{url}/messages"

    def _validate_credentials(self) -> None:
        """Validates that an API key is present."""
        if not self.api_key:
            raise MissingApiKeyError()

    def _record_finish_reason(self, chunk: dict[str, Any]) -> str | None:
        chunk_type = chunk.get("type")
        reason = None
        if chunk_type == "message_delta":
            delta = chunk.get("delta")
            if isinstance(delta, dict) and delta.get("stop_reason"):
                reason = str(delta["stop_reason"])
        elif chunk.get("stop_reason"):
            reason = str(chunk["stop_reason"])
        if reason:
            self.last_finish_reason = reason
        return reason

    async def _consume_sse_stream(
        self,
        lines_iter: AsyncIterator[str],
    ) -> AsyncGenerator[str, None]:
        saw_terminal = False
        local_finish_reason: str | None = None

        def _on_done() -> None:
            nonlocal saw_terminal
            saw_terminal = True

        def _on_chunk(chunk: dict[str, Any]) -> None:
            nonlocal local_finish_reason, saw_terminal
            if chunk.get("type") == "message_stop":
                saw_terminal = True
            reason = self._record_finish_reason(chunk)
            if reason:
                local_finish_reason = reason

        yielded_any = False
        async for token in parse_sse_lines(lines_iter, _on_chunk, _on_done):
            yielded_any = True
            yield token

        validate_stream_completion(
            yielded_any=yielded_any,
            saw_terminal=saw_terminal,
            finish_reason=local_finish_reason,
        )

    def _get_headers(self) -> dict[str, str]:
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": self.ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        if self.custom_headers:
            for k, v in self.custom_headers.items():
                headers[str(k)] = str(v)
        return headers

    def _prepare_anthropic_payload(
        self,
        messages: list[ChatMessage],
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int = 1024,
        stream: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """Separates system prompt and formats messages for Anthropic API."""
        system_content = ""
        user_assistant_msgs: list[dict[str, str]] = []

        for m in messages:
            role = m.role if hasattr(m, "role") else m.get("role")
            content = m.content if hasattr(m, "content") else m.get("content")
            if role == "system":
                system_content = (system_content + "\n" + content).strip() if system_content else content
            else:
                user_assistant_msgs.append({
                    "role": "user" if role == "user" else "assistant",
                    "content": content,
                })

        # Anthropic requires:
        # 1. Non-empty string for each message content (>= 1 char)
        # 2. Alternating user/assistant roles (consecutive same roles must be merged)
        # 3. First message must be 'user'
        merged_msgs: list[dict[str, str]] = []
        for msg_dict in user_assistant_msgs:
            role = msg_dict["role"]
            raw_content = msg_dict.get("content") or ""
            content = str(raw_content).strip()
            if not content:
                content = "..."

            if merged_msgs and merged_msgs[-1]["role"] == role:
                merged_msgs[-1]["content"] += "\n\n" + content
            else:
                merged_msgs.append({"role": role, "content": content})

        if not merged_msgs:
            merged_msgs.append({"role": "user", "content": "Hello"})
        elif merged_msgs[0]["role"] != "user":
            merged_msgs.insert(0, {"role": "user", "content": "Hello"})

        resolved_model = model or self.default_model
        payload: dict[str, Any] = {
            "model": resolved_model,
            "messages": merged_msgs,
            "max_tokens": max_tokens,
            "stream": stream,
        }
        if system_content:
            payload["system"] = system_content
        effort = kwargs.get("reasoning_effort", self.reasoning_effort)
        if effort == "none":
            payload["output_config"] = {"effort": "low"}
            for prefix, mode in _THINKING_OFF_BY_PREFIX.items():
                if resolved_model.startswith(prefix):
                    payload["thinking"] = {"type": mode}
                    break
        elif effort in ("low", "medium", "high"):
            payload["output_config"] = {"effort": effort}

        for k, v in kwargs.items():
            if k not in _SKIP_PAYLOAD_KEYS:
                payload[k] = v

        return payload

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

        max_retries = int(kwargs.get("max_retries", self.extra_config.get("max_retries", 3)))
        client_override = kwargs.get("client_override") or getattr(self, "mock_server", None) or getattr(self, "client_override", None)
        default_base_delay = 0.01 if client_override else 1.0
        base_delay = float(kwargs.get("base_delay", self.extra_config.get("base_delay", default_base_delay)))

        if client_override:
            for attempt in range(max_retries + 1):
                resp = await client_override.post(url, json=payload, headers=headers)
                if resp.status_code in (401, 403):
                    raise ValueError(f"Anthropic authentication failed ({resp.status_code}): {resp.text}")
                if resp.status_code in TRANSIENT_STATUS_CODES:
                    if attempt < max_retries:
                        retry_after = parse_retry_after(getattr(resp, "headers", None))
                        delay = calculate_backoff_delay(attempt, base_delay, retry_after)
                        logger.warning("Anthropic client_override returned %d. Retrying (%d/%d) in %.2fs...", resp.status_code, attempt + 1, max_retries, delay)
                        await asyncio.sleep(delay)
                        continue
                    raise RuntimeError(f"Anthropic API returned {resp.status_code}: {resp.text}")
                if resp.status_code != 200:
                    raise RuntimeError(f"Anthropic API returned {resp.status_code}: {resp.text}")
                data = resp.json()
                self._record_finish_reason(data)
                return LLMResponse(content=_extract_content_text(data), usage=None)

        allow_private = bool(self.extra_config.get("allow_private", False))
        from galgame2voice.security.url_guard import assert_llm_url_safe
        await assert_llm_url_safe(url, allow_private=allow_private)

        for attempt in range(max_retries + 1):
            if attempt:
                await assert_llm_url_safe(url, allow_private=allow_private)
            client = get_shared_async_client(factory=create_async_client, trust_env=False) if is_local_or_lan_url(url) else get_shared_async_client(factory=create_async_client)
            try:
                resp = await client.post(url, json=payload, headers=headers, timeout=timeout_s)
            except TRANSIENT_NETWORK_EXCEPTIONS as exc:
                if attempt < max_retries:
                    delay = calculate_backoff_delay(attempt, base_delay)
                    logger.warning(
                        "Transient network error connecting to %s (%s: %s). Retrying (%d/%d) in %.2fs...",
                        url, type(exc).__name__, exc, attempt + 1, max_retries, delay
                    )
                    await asyncio.sleep(delay)
                    continue
                raise RuntimeError(f"Network error connecting to {url}: {exc}") from exc

            if resp.status_code in (401, 403):
                raise ValueError(f"Anthropic authentication failed ({resp.status_code}): {resp.text}")

            if resp.status_code in TRANSIENT_STATUS_CODES:
                if attempt < max_retries:
                    retry_after = parse_retry_after(resp.headers)
                    delay = calculate_backoff_delay(attempt, base_delay, retry_after)
                    logger.warning(
                        "Anthropic API returned HTTP %d. Retrying (%d/%d) in %.2fs...",
                        resp.status_code, attempt + 1, max_retries, delay
                    )
                    await asyncio.sleep(delay)
                    continue
                raise RuntimeError(f"Anthropic API error ({resp.status_code}): {resp.text}")

            if resp.status_code != 200:
                raise RuntimeError(f"Anthropic API error ({resp.status_code}): {resp.text}")

            if is_html_response(resp):
                raise WebpageEndpointError(url)
            data = resp.json()
            self._record_finish_reason(data)
            return LLMResponse(content=_extract_content_text(data), usage=None)
        raise RuntimeError("Max retries exceeded without a response")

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

        max_retries = int(kwargs.get("max_retries", self.extra_config.get("max_retries", 3)))
        client_override = kwargs.get("client_override") or getattr(self, "mock_server", None) or getattr(self, "client_override", None)
        default_base_delay = 0.01 if client_override else 1.0
        base_delay = float(kwargs.get("base_delay", self.extra_config.get("base_delay", default_base_delay)))

        if client_override:
            for attempt in range(max_retries + 1):
                resp = await client_override.post(url, json=payload, headers=headers)
                if resp.status_code in (401, 403):
                    raise ValueError(f"Anthropic authentication failed ({resp.status_code}): {resp.text}")
                if resp.status_code in TRANSIENT_STATUS_CODES:
                    if attempt < max_retries:
                        retry_after = parse_retry_after(getattr(resp, "headers", None))
                        delay = calculate_backoff_delay(attempt, base_delay, retry_after)
                        await asyncio.sleep(delay)
                        continue
                    raise RuntimeError(f"Anthropic API returned status {resp.status_code}: {resp.text}")
                if resp.status_code != 200:
                    raise RuntimeError(f"Anthropic API returned status {resp.status_code}: {resp.text}")

                async def _mock_lines_iter(text: str = resp.text) -> AsyncGenerator[str, None]:
                    for line in text.split("\n"):
                        yield line

                async for token in self._consume_sse_stream(_mock_lines_iter()):
                    yield token
                return

        allow_private = bool(self.extra_config.get("allow_private", False))
        from galgame2voice.security.url_guard import assert_llm_url_safe
        await assert_llm_url_safe(url, allow_private=allow_private)

        retry_wait_s = 0.0
        for attempt in range(max_retries + 1):
            if attempt:
                await assert_llm_url_safe(url, allow_private=allow_private)
            client = get_shared_async_client(factory=create_async_client, trust_env=False) if is_local_or_lan_url(url) else get_shared_async_client(factory=create_async_client)
            stream_ctx = None
            try:
                stream_ctx = client.stream("POST", url, json=payload, headers=headers, timeout=timeout)
                response = await stream_ctx.__aenter__()
            except TRANSIENT_NETWORK_EXCEPTIONS as exc:
                await aclose_stream_context(stream_ctx)
                if attempt < max_retries and should_retry_network_error(exc):
                    delay = calculate_backoff_delay(attempt, base_delay)
                    logger.warning(
                        "Streaming connection error to %s (%s). Retrying (%d/%d) in %.2fs...",
                        url, exc, attempt + 1, max_retries, delay
                    )
                    await asyncio.sleep(delay)
                    continue
                raise RuntimeError(f"Streaming request failed to {url}: {exc}") from exc
            except BaseException:
                await aclose_stream_context(stream_ctx)
                raise

            if response.status_code in (401, 403):
                try:
                    err_body = await response.aread()
                finally:
                    await aclose_stream_context(stream_ctx)
                raise ValueError(f"Anthropic auth failed ({response.status_code}): {err_body.decode('utf-8', errors='ignore')}")

            if response.status_code in TRANSIENT_STATUS_CODES:
                try:
                    err_body = await response.aread()
                finally:
                    await aclose_stream_context(stream_ctx)
                retry_after = parse_retry_after(response.headers)
                delay = calculate_backoff_delay(attempt, base_delay, retry_after)
                if attempt < max_retries and not retry_wait_outlasts_page(retry_after, retry_wait_s + delay):
                    retry_wait_s += delay
                    logger.warning(
                        "Anthropic streaming endpoint returned HTTP %d. Retrying (%d/%d) in %.2fs...",
                        response.status_code, attempt + 1, max_retries, delay
                    )
                    await asyncio.sleep(delay)
                    continue
                if response.status_code == 429:
                    raise RateLimitedError(
                        f"Anthropic API error (429): {err_body.decode('utf-8', errors='ignore')}",
                        retry_after_s=retry_after,
                    )
                raise RuntimeError(f"Anthropic API error ({response.status_code}): {err_body.decode('utf-8', errors='ignore')}")

            if response.status_code != 200:
                try:
                    err_body = await response.aread()
                finally:
                    await aclose_stream_context(stream_ctx)
                raise RuntimeError(f"Anthropic API error ({response.status_code}): {err_body.decode('utf-8', errors='ignore')}")

            if is_html_response(response):
                await aclose_stream_context(stream_ctx)
                raise WebpageEndpointError(url)

            yielded_any = False
            try:
                if is_json_response(response):
                    # Some relays ignore stream:true and send one JSON body: an error, or the whole message.
                    body = (await response.aread()).decode("utf-8", errors="ignore")
                    await aclose_stream_context(stream_ctx)
                    stream_ctx = None
                    try:
                        data = response.json()
                    except ValueError:
                        # Not JSON: SSE sent under the wrong content type.
                        async def _body_lines(text: str = body) -> AsyncGenerator[str, None]:
                            for line in text.split("\n"):
                                yield line

                        lines: AsyncIterator[str] = _body_lines()
                    else:
                        if (
                            not isinstance(data, dict)
                            or data.get("error")
                            or data.get("type") not in (None, "message")
                            or not isinstance(data.get("content"), list)
                        ):
                            raise RuntimeError(f"Anthropic API error ({response.status_code}): {body}")
                        content = _extract_content_text(data)
                        if content:
                            yielded_any = True
                            yield content
                        validate_stream_completion(
                            yielded_any=yielded_any,
                            saw_terminal=True,
                            finish_reason=self._record_finish_reason(data),
                        )
                        return
                else:
                    lines = response.aiter_lines()

                async for token in self._consume_sse_stream(lines):
                    yielded_any = True
                    yield token
                return
            except TRANSIENT_NETWORK_EXCEPTIONS as exc:
                if not yielded_any and attempt < max_retries and should_retry_network_error(exc):
                    delay = calculate_backoff_delay(attempt, base_delay)
                    logger.warning(
                        "Anthropic streaming read error from %s (%s). Retrying (%d/%d) in %.2fs...",
                        url, exc, attempt + 1, max_retries, delay
                    )
                    await asyncio.sleep(delay)
                    continue
                raise RuntimeError(f"Streaming request failed to {url}: {exc}") from exc
            finally:
                await aclose_stream_context(stream_ctx)

    async def list_models(self) -> list[str]:
        """Returns known Anthropic Claude models."""
        return [
            "claude-sonnet-5-5",
            "claude-haiku-5-5",
            "claude-opus-5-5",
        ]

    async def test_connection(self, model: str | None = None) -> TestResult:
        """Tests Anthropic API credentials with a minimal prompt."""
        from galgame2voice.utils.error_diagnostics import format_provider_error

        if not self.api_key:
            diag = format_provider_error(
                provider_id="anthropic",
                status_code=None,
                raw_error="Authentication failed: API key is not configured",
                api_key_configured=False,
            )
            return TestResult(
                success=False,
                message="Authentication failed: Invalid API key",
                latency_ms=None,
                error_code=diag.get("error_code"),
                error=diag.get("error"),
                diagnostic=diag.get("diagnostic"),
                status_code=diag.get("status_code"),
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
            diag = format_provider_error(
                provider_id="anthropic",
                status_code=exc_status,
                raw_error=exc,
                api_key_configured=bool(self.api_key),
            )
            resolved_status = exc_status if exc_status is not None else diag.get("status_code")
            logger.warning(
                "Anthropic connectivity check failed (status=%s): %s",
                resolved_status,
                sanitized_exc,
            )
            return TestResult(
                success=False,
                message=f"Anthropic connection failed: {sanitized_exc}",
                latency_ms=latency,
                error_code=diag.get("error_code"),
                error=diag.get("error"),
                diagnostic=diag.get("diagnostic"),
                status_code=diag.get("status_code"),
            )
