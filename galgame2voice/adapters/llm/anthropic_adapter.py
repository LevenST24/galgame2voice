"""
Anthropic Claude Native LLM Adapter for galgame2voice.
Implements native Anthropic /v1/messages API with x-api-key headers,
system parameter separation, content_block_delta streaming, and exponential backoff retry.
"""

import contextlib
import asyncio
import logging
import time
from typing import Any, AsyncGenerator, AsyncIterator

from galgame2voice.adapters.base import (
    BaseLLMAdapter,
    ChatMessage,
    LLMResponse,
    StreamRetryPolicy,
    TestResult,
    TRANSIENT_STATUS_CODES,
    calculate_backoff_delay,
    configured_reasoning_effort,
    get_llm_http_client,
    iter_text_lines,
    parse_retry_after,
    parse_sse_lines,
    post_json_with_retry,
    stream_llm_with_retry,
    stream_request_timeout,
    validate_stream_completion,
)
from galgame2voice.services.pictures import read_picture
from galgame2voice.utils.error_diagnostics import format_provider_error
from galgame2voice.utils.http_client import create_async_client, get_shared_async_client
from galgame2voice.utils.logger import sanitize_error_detail

logger = logging.getLogger("galgame2voice.adapters.llm.anthropic")

_THINKING_OFF_BY_PREFIX = {
    "claude-sonnet-5-5": "between_tools",
    "claude-haiku-5-5": "disabled",
}
_SKIP_PAYLOAD_KEYS = (
    "reasoning_effort", "top_p", "top_k", "frequency_penalty", "presence_penalty",
    "client_override", "custom_headers", "timeout_s", "max_retries", "base_delay",
)
_ANTHROPIC_CHAT_RETRY_POLICY = StreamRetryPolicy(
    auth_error_template="Anthropic authentication failed ({status}): {body}",
    rate_limit_template="Anthropic API error ({status}): {body}",
    status_error_template="Anthropic API error ({status}): {body}",
    log_prefix="Anthropic API",
)
_ANTHROPIC_STREAM_RETRY_POLICY = StreamRetryPolicy(
    auth_error_template="Anthropic auth failed ({status}): {body}",
    rate_limit_template="Anthropic API error ({status}): {body}",
    status_error_template="Anthropic API error ({status}): {body}",
    log_prefix="Anthropic streaming",
)


def _extract_content_text(data: dict[str, Any]) -> str:
    """Concatenates text blocks from an Anthropic messages response."""
    return "".join(
        block.get("text", "")
        for block in data.get("content", [])
        if block.get("type") == "text"
    )


def _blocks(content: str | list[dict[str, Any]]) -> list[dict[str, Any]]:
    return content if isinstance(content, list) else [{"type": "text", "text": content}]


def _normalize_anthropic_messages(messages: list[ChatMessage]) -> tuple[str, list[dict[str, Any]]]:
    """Separates system prompt and normalizes alternating non-empty user/assistant turns."""
    system_parts: list[str] = []
    merged_msgs: list[dict[str, Any]] = []

    for m in messages:
        role = m.get("role") if isinstance(m, dict) else m.role
        raw_content = m.get("content") if isinstance(m, dict) else m.content
        if role == "system":
            if raw_content:
                system_parts.append(str(raw_content))
            continue
        norm_role = "user" if role == "user" else "assistant"
        content: str | list[dict[str, Any]] = str(raw_content or "").strip() or "..."
        picture = None if isinstance(m, dict) or not m.picture else read_picture(m.picture)
        if picture is not None:
            source = {"type": "base64", "media_type": picture[0], "data": picture[1]}
            content = [{"type": "image", "source": source}, *_blocks(content)]
        if merged_msgs and merged_msgs[-1]["role"] == norm_role:
            before = merged_msgs[-1]["content"]
            if isinstance(before, str) and isinstance(content, str):
                merged_msgs[-1]["content"] = f"{before}\n\n{content}"
            else:
                merged_msgs[-1]["content"] = [*_blocks(before), *_blocks(content)]
        else:
            merged_msgs.append({"role": norm_role, "content": content})

    if not merged_msgs or merged_msgs[0]["role"] != "user":
        merged_msgs.insert(0, {"role": "user", "content": "Hello"})

    return "\n".join(system_parts).strip(), merged_msgs


def _system_param(system: str, messages: list[ChatMessage], model: str) -> str | list[dict[str, Any]]:
    """The system prompt, with its unchanging start marked for Claude's prompt cache.

    Claude only caches what is marked. Other models behind a compatible endpoint get the plain text.
    """
    first = next((m for m in messages if isinstance(m, ChatMessage) and m.role == "system"), None)
    fixed = first.content[:first.stable_chars] if first is not None else ""
    if "claude" not in model.lower() or not fixed.strip() or not system.startswith(fixed):
        return system
    blocks: list[dict[str, Any]] = [{"type": "text", "text": fixed, "cache_control": {"type": "ephemeral"}}]
    if system[len(fixed):].strip():
        blocks.append({"type": "text", "text": system[len(fixed):]})
    return blocks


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

    def _parse_non_stream_json_reply(self, data: Any, body: str, status_code: int) -> tuple[str | None, str | None]:
        if (
            not isinstance(data, dict)
            or data.get("error")
            or data.get("type") not in (None, "message")
            or not isinstance(data.get("content"), list)
        ):
            raise RuntimeError(f"Anthropic API error ({status_code}): {body}")
        content = _extract_content_text(data)
        return (content or None), self._record_finish_reason(data)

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
        system_content, merged_msgs = _normalize_anthropic_messages(messages)
        resolved_model = model or self.default_model
        payload: dict[str, Any] = {
            "model": resolved_model,
            "messages": merged_msgs,
            "max_tokens": max_tokens,
            "stream": stream,
        }
        if system_content:
            payload["system"] = _system_param(system_content, messages, resolved_model)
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

    def _resolve_client_override(self, kwargs: dict[str, Any]) -> Any:
        return kwargs.get("client_override") or getattr(self, "mock_server", None) or getattr(self, "client_override", None)

    async def _post_client_override(
        self,
        client_override: Any,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
        max_retries: int,
        base_delay: float,
        *,
        status_template: str,
    ) -> Any:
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
                raise RuntimeError(status_template.format(status=resp.status_code, body=resp.text))
            if resp.status_code != 200:
                raise RuntimeError(status_template.format(status=resp.status_code, body=resp.text))
            return resp
        raise RuntimeError("Max retries exceeded without a response")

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
