"""
Helper functions for the Anthropic Claude Native LLM Adapter.
"""

import asyncio
from typing import Any, AsyncGenerator, AsyncIterator, Callable

from galgame2voice.adapters.base import (
    ChatMessage,
    StreamRetryPolicy,
    TestResult,
    TRANSIENT_STATUS_CODES,
    calculate_backoff_delay,
    parse_retry_after,
    parse_sse_lines,
    validate_stream_completion,
)
from galgame2voice.utils.error_diagnostics import format_provider_error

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


def _normalize_anthropic_messages(messages: list[ChatMessage]) -> tuple[str, list[dict[str, str]]]:
    """Separates system prompt and normalizes alternating non-empty user/assistant turns."""
    system_parts: list[str] = []
    merged_msgs: list[dict[str, str]] = []

    for m in messages:
        role = m.get("role") if isinstance(m, dict) else m.role
        raw_content = m.get("content") if isinstance(m, dict) else m.content
        if role == "system":
            if raw_content:
                system_parts.append(str(raw_content))
            continue
        norm_role = "user" if role == "user" else "assistant"
        content = str(raw_content or "").strip() or "..."
        if merged_msgs and merged_msgs[-1]["role"] == norm_role:
            merged_msgs[-1]["content"] += "\n\n" + content
        else:
            merged_msgs.append({"role": norm_role, "content": content})

    if not merged_msgs or merged_msgs[0]["role"] != "user":
        merged_msgs.insert(0, {"role": "user", "content": "Hello"})

    return "\n".join(system_parts).strip(), merged_msgs


def build_messages_url(base_url: str) -> str:
    """Returns the /v1/messages endpoint for the configured base URL."""
    url = base_url.rstrip("/")
    if url.endswith("/messages"):
        return url
    if not url.endswith("/v1"):
        url = f"{url}/v1"
    return f"{url}/messages"


def extract_finish_reason(chunk: dict[str, Any]) -> str | None:
    """Extracts stop_reason from an Anthropic response or SSE chunk."""
    chunk_type = chunk.get("type")
    if chunk_type == "message_delta":
        delta = chunk.get("delta")
        if isinstance(delta, dict) and delta.get("stop_reason"):
            return str(delta["stop_reason"])
        return None
    if chunk.get("stop_reason"):
        return str(chunk["stop_reason"])
    return None


def parse_non_stream_json_reply(data: Any, body: str, status_code: int) -> tuple[str | None, str | None]:
    """Parses a non-streaming Anthropic JSON reply or raises on error payloads."""
    if (
        not isinstance(data, dict)
        or data.get("error")
        or data.get("type") not in (None, "message")
        or not isinstance(data.get("content"), list)
    ):
        raise RuntimeError(f"Anthropic API error ({status_code}): {body}")
    content = _extract_content_text(data)
    return (content or None), extract_finish_reason(data)


async def consume_sse_stream(
    lines_iter: AsyncIterator[str],
    on_finish_reason: Callable[[str], None] | None = None,
) -> AsyncGenerator[str, None]:
    """Consumes Anthropic SSE lines, yielding text tokens and validating stream completion."""
    saw_terminal = False
    local_finish_reason: str | None = None

    def _on_done() -> None:
        nonlocal saw_terminal
        saw_terminal = True

    def _on_chunk(chunk: dict[str, Any]) -> None:
        nonlocal local_finish_reason, saw_terminal
        if chunk.get("type") == "message_stop":
            saw_terminal = True
        reason = extract_finish_reason(chunk)
        if reason:
            local_finish_reason = reason
            if on_finish_reason is not None:
                on_finish_reason(reason)

    yielded_any = False
    async for token in parse_sse_lines(lines_iter, _on_chunk, _on_done):
        yielded_any = True
        yield token

    validate_stream_completion(
        yielded_any=yielded_any,
        saw_terminal=saw_terminal,
        finish_reason=local_finish_reason,
    )


def build_anthropic_headers(
    api_key: str,
    anthropic_version: str,
    custom_headers: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Builds request headers for the Anthropic /v1/messages API."""
    headers = {
        "x-api-key": api_key,
        "anthropic-version": anthropic_version,
        "content-type": "application/json",
    }
    if custom_headers:
        for k, v in custom_headers.items():
            headers[str(k)] = str(v)
    return headers


def prepare_anthropic_payload(
    messages: list[ChatMessage],
    *,
    default_model: str,
    default_reasoning_effort: str | None = None,
    model: str | None = None,
    max_tokens: int = 1024,
    stream: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    """Separates system prompt and formats messages for Anthropic API."""
    system_content, merged_msgs = _normalize_anthropic_messages(messages)
    resolved_model = model or default_model
    payload: dict[str, Any] = {
        "model": resolved_model,
        "messages": merged_msgs,
        "max_tokens": max_tokens,
        "stream": stream,
    }
    if system_content:
        payload["system"] = system_content
    effort = kwargs.get("reasoning_effort", default_reasoning_effort)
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


async def post_client_override(
    client_override: Any,
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    max_retries: int,
    base_delay: float,
    *,
    status_template: str,
) -> Any:
    """Posts to a mock/override client with transient status retry handling."""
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


def build_test_connection_error(
    *,
    raw_error: Any,
    message: str,
    status_code: int | None,
    api_key_configured: bool,
    latency_ms: float | None = None,
) -> TestResult:
    """Builds a structured TestResult for Anthropic connection failures."""
    diag = format_provider_error(
        provider_id="anthropic",
        status_code=status_code,
        raw_error=raw_error,
        api_key_configured=api_key_configured,
    )
    return TestResult(
        success=False,
        message=message,
        latency_ms=latency_ms,
        error_code=diag.get("error_code"),
        error=diag.get("error"),
        diagnostic=diag.get("diagnostic"),
        status_code=diag.get("status_code"),
    )
