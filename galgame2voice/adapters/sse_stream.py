"""SSE stream parsing and progress-hook helpers for LLM adapters."""

from contextvars import ContextVar, Token
import json
import logging
from typing import Any, AsyncIterator, Callable

from galgame2voice.utils.error_diagnostics import (
    CONTENT_FILTER_FINISH_REASONS,
    STREAM_TRUNCATED_CONTENT_FILTERED,
    STREAM_TRUNCATED_ON_LENGTH,
    StreamIncompleteError,
    StreamTruncatedError,
)

logger = logging.getLogger("galgame2voice.adapters.sse_stream")

# The chat producer installs this for one reply. Reasoning text never leaves the parser.
_stream_progress_hook: ContextVar[Callable[[str], None] | None] = ContextVar(
    "g2v_stream_progress_hook",
    default=None,
)

# The token counts the provider reports for the reply being read, for whoever installed the dict.
_stream_usage: ContextVar[dict[str, int] | None] = ContextVar("g2v_stream_usage", default=None)


def _is_typed_part(part: Any, part_type: str) -> bool:
    return isinstance(part, dict) and part.get("type") == part_type


def content_text(content: Any) -> str:
    """Reply text of an OpenAI-compatible message or delta ``content``.

    Mistral's reasoning models (Magistral) send ``content`` as a list of typed parts and put
    their thinking in ``{"type": "thinking"}`` parts; only the ``{"type": "text"}`` parts are
    the reply.
    """
    if isinstance(content, list):
        return "".join(
            part["text"] for part in content if _is_typed_part(part, "text") and isinstance(part.get("text"), str)
        )
    return str(content)


def _has_thinking_part(content: Any) -> bool:
    if not isinstance(content, list):
        return False
    for part in content:
        if not _is_typed_part(part, "thinking"):
            continue
        thinking = part.get("thinking")
        if _has_reasoning_text(thinking) or (isinstance(thinking, list) and _has_reasoning_text(content_text(thinking))):
            return True
    return False


def extract_stream_token(chunk: dict[str, Any]) -> str | None:
    """
    Extracts delta text token from raw OpenAI or Anthropic streaming SSE JSON chunks.
    Raises RuntimeError if provider returns an explicit stream error object.
    """
    if not isinstance(chunk, dict):
        return None

    if chunk.get("type") == "error":
        err = chunk.get("error", {})
        raise RuntimeError(f"Anthropic stream error: {err}")

    # Explicit provider error payload (must check truthiness: ignore {"error": null} or {"error": false})
    if chunk.get("error"):
        err = chunk["error"]
        if isinstance(err, dict):
            meta = " ".join(
                f"{k}={err[k]}" for k in ("code", "status", "type") if err.get(k) not in (None, "")
            )
            msg = err.get("message") or str(err)
            detail = f"{meta}: {msg}" if meta else msg
        else:
            detail = str(err)
        raise RuntimeError(f"Streaming error from provider: {detail}")

    # OpenAI-compatible format: choices[0].delta.content
    choices = chunk.get("choices")
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            delta = first.get("delta")
            if isinstance(delta, dict):
                content = delta.get("content")
                if content is not None:
                    return content_text(content)
            if "text" in first and isinstance(first["text"], str):
                return first["text"]

    # Anthropic Claude format: type="content_block_delta", delta.text
    if chunk.get("type") == "content_block_delta":
        delta = chunk.get("delta", {})
        if isinstance(delta, dict):
            text = delta.get("text")
            if text is not None:
                return str(text)

    return None


def bind_stream_progress_hook(hook: Callable[[str], None] | None) -> Token[Callable[[str], None] | None]:
    """Installs the per-reply progress hook seen by parse_sse_lines on this task."""
    return _stream_progress_hook.set(hook)


def reset_stream_progress_hook(token: Token[Callable[[str], None] | None]) -> None:
    """Restores the progress hook that was current before bind_stream_progress_hook."""
    _stream_progress_hook.reset(token)


def bind_stream_usage(usage: dict[str, int]) -> Token[dict[str, int] | None]:
    """Fills ``usage`` with prompt, completion and, where told, cached tokens of the reply read on this task."""
    return _stream_usage.set(usage)


def reset_stream_usage(token: Token[dict[str, int] | None]) -> None:
    _stream_usage.reset(token)


def _reported_usage(chunk: dict[str, Any]) -> dict[str, Any] | None:
    """The ``usage`` object of a chunk: at the top, in Kimi's first choice or in Claude's message_start."""
    choices, message = chunk.get("choices"), chunk.get("message")
    first = choices[0] if isinstance(choices, list) and choices else None
    for owner in (chunk, first, message):
        usage = owner.get("usage") if isinstance(owner, dict) else None
        if isinstance(usage, dict):
            return usage
    return None


def _note_usage(chunk: dict[str, Any]) -> None:
    """Keeps the newest counts; some providers report a growing total with every chunk."""
    noted = _stream_usage.get()
    usage = _reported_usage(chunk) if noted is not None else None
    if noted is None or usage is None:
        return

    def count(value: Any) -> int | None:
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None

    details = usage.get("prompt_tokens_details")
    prompt, completion = count(usage.get("prompt_tokens")), count(usage.get("completion_tokens"))
    cached = count(details.get("cached_tokens")) if isinstance(details, dict) else None
    for key in ("prompt_cache_hit_tokens", "cached_tokens", "cache_read_input_tokens"):  # DeepSeek, Kimi, Claude
        cached = count(usage.get(key)) if cached is None else cached
    if prompt is None and (fresh := count(usage.get("input_tokens"))) is not None:
        # Claude counts what it read from or wrote to its cache apart from the rest of the prompt.
        prompt = fresh + (cached or 0) + (count(usage.get("cache_creation_input_tokens")) or 0)
    if completion is None:
        completion = count(usage.get("output_tokens"))
    for name, value in (("prompt", prompt), ("completion", completion), ("cached", cached)):
        if value is not None:
            noted[name] = value


def notify_retry_wait() -> None:
    """Reports that the provider was busy and the request will be sent again after a wait."""
    hook = _stream_progress_hook.get()
    if hook is not None:
        hook("retrying")


def _has_reasoning_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _progress_stage(chunk: dict[str, Any]) -> str | None:
    """Returns a progress stage for model thinking, without the thinking text."""
    choices = chunk.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        delta = choices[0].get("delta")
        if isinstance(delta, dict) and (
            _has_reasoning_text(delta.get("reasoning_content"))
            or _has_reasoning_text(delta.get("reasoning"))
            or _has_thinking_part(delta.get("content"))
        ):
            return "thinking"
    if chunk.get("type") == "content_block_delta":
        delta = chunk.get("delta")
        if (
            isinstance(delta, dict)
            and delta.get("type") == "thinking_delta"
            and _has_reasoning_text(delta.get("thinking"))
        ):
            return "thinking"
    return None


def _notify_stream_progress(chunk: dict[str, Any]) -> None:
    stage = _progress_stage(chunk)
    if stage is None:
        return
    hook = _stream_progress_hook.get()
    if hook is not None:
        hook(stage)


def _parse_and_extract_token(text: str, on_chunk: Callable[[dict[str, Any]], Any] | None = None) -> tuple[bool, str | None]:
    """Attempts to decode JSON and extract token. Returns (is_valid_json, token)."""
    try:
        chunk = json.loads(text)
        if on_chunk and isinstance(chunk, dict):
            on_chunk(chunk)
        token = extract_stream_token(chunk)
        if isinstance(chunk, dict):
            _notify_stream_progress(chunk)
            _note_usage(chunk)
        return True, token
    except (json.JSONDecodeError, TypeError):
        return False, None


def _extract_sse_data(line: str, has_buffer: bool) -> str | None:
    """Extracts data content from an SSE line, accounting for data: prefixes and continuation lines."""
    if line.startswith("data: "):
        return line[6:]
    if line.startswith("data:"):
        return line[5:].lstrip()
    if has_buffer and not any(line.startswith(prefix) for prefix in ("event:", "id:", "retry:")):
        return line
    return None


def _flush_sse_data_buffer(data_buffer: list[str], on_chunk: Callable[[dict[str, Any]], Any] | None = None) -> tuple[str | None, bool]:
    """Flushes data buffer into a combined payload. Returns (token, is_done)."""
    if not data_buffer:
        return None, False
    combined_data = "\n".join(data_buffer).strip()
    data_buffer.clear()
    if combined_data == "[DONE]":
        return None, True
    if not combined_data:
        return None, False
    is_json, token = _parse_and_extract_token(combined_data, on_chunk)
    if is_json and token:
        return token, False
    return None, False


async def parse_sse_lines(
    lines_iter: AsyncIterator[str],
    on_chunk: Callable[[dict[str, Any]], Any] | None = None,
    on_done: Callable[[], None] | None = None,
) -> AsyncIterator[str]:
    """
    Asynchronously parses Server-Sent Events (SSE) lines into text tokens.
    Guarantees resilience against:
    - Fragmented lines / multi-line data blocks
    - Malformed or partial JSON chunks (retried across lines, then skipped without logging)
    - SSE comments (: keepalive)
    - Whitespace variations in 'data:' prefix
    - Stream termination tokens ([DONE])
    """
    data_buffer: list[str] = []

    async for raw_line in lines_iter:
        line = raw_line.rstrip("\r\n")
        stripped = line.strip()

        if not stripped:
            # Blank line: event boundary per SSE standard
            token, is_done = _flush_sse_data_buffer(data_buffer, on_chunk)
            if is_done and on_done:
                on_done()
            if is_done:
                break
            if token:
                yield token
            continue

        if stripped.startswith(":"):
            # Comment or keepalive
            continue

        data_str = _extract_sse_data(line, bool(data_buffer))

        if data_str is not None:
            if data_str.strip() == "[DONE]":
                if on_done:
                    on_done()
                break

            if data_buffer:
                # 1. Try joining with accumulated buffer
                joined = "\n".join(data_buffer + [data_str])
                is_json, token = _parse_and_extract_token(joined, on_chunk)
                if is_json:
                    if token:
                        yield token
                    data_buffer.clear()
                    continue

                # 2. Joined parse failed: check if data_str alone is a valid standalone chunk.
                # If so, the prior buffer was corrupted/unfinishable: discard it and process data_str.
                is_json, token = _parse_and_extract_token(data_str, on_chunk)
                if is_json:
                    data_buffer.clear()
                    if token:
                        yield token
                    continue

                # Both joined and standalone failed: keep accumulating
                data_buffer.append(data_str)
            else:
                # Buffer is empty: try eager single-line parse (supports streams without blank delimiters)
                is_json, token = _parse_and_extract_token(data_str, on_chunk)
                if is_json:
                    if token:
                        yield token
                else:
                    data_buffer.append(data_str)

    # Flush any trailing buffer
    token, is_done = _flush_sse_data_buffer(data_buffer, on_chunk)
    if is_done and on_done:
        on_done()
    if token:
        yield token


async def aclose_stream_context(stream_ctx: Any = None, client: Any = None) -> None:
    """Defensively closes an httpx stream context and client, absorbing any cleanup exceptions."""
    if stream_ctx is not None:
        try:
            await stream_ctx.__aexit__(None, None, None)
        except Exception as exc:
            logger.debug("Failed closing stream context: %s", exc)
    if client is not None:
        try:
            await client.aclose()
        except Exception as exc:
            logger.debug("Failed closing client: %s", exc)


def is_html_response(response: Any) -> bool:
    """True when the endpoint answered with a web page (Content-Type text/html) instead of an API reply."""
    content_type = response.headers.get("content-type", "")
    return content_type.split(";", 1)[0].strip().lower() == "text/html"


def is_json_response(response: Any) -> bool:
    """True when a streaming request got one plain JSON body (a relay's error or non-stream reply) instead of SSE."""
    content_type = response.headers.get("content-type", "")
    return content_type.split(";", 1)[0].strip().lower() == "application/json"


async def iter_text_lines(text: str) -> AsyncIterator[str]:
    """Yields newline-delimited lines asynchronously from an in-memory string."""
    for line in text.split("\n"):
        yield line


def validate_stream_completion(
    *,
    yielded_any: bool,
    saw_terminal: bool,
    finish_reason: str | None,
    length_reasons: tuple[str, ...] = ("length", "MAX_TOKENS", "max_tokens"),
    content_filter_reasons: tuple[str, ...] = CONTENT_FILTER_FINISH_REASONS,
) -> None:
    """
    Validates that a streaming LLM response completed cleanly.
    Raises StreamTruncatedError if length limit or content filter was reached after yielding tokens.
    Raises StreamIncompleteError if the stream ended abruptly without any terminal signal,
    or if the provider reported that inference was interrupted after yielding tokens.
    """
    if yielded_any and finish_reason in length_reasons:
        raise StreamTruncatedError(
            STREAM_TRUNCATED_ON_LENGTH,
            stopped_on_length=True,
        )
    if yielded_any and finish_reason in content_filter_reasons:
        raise StreamTruncatedError(
            STREAM_TRUNCATED_CONTENT_FILTERED,
            stopped_on_length=False,
        )
    interrupted = yielded_any and finish_reason in ("insufficient_system_resource", "network_error")
    if interrupted or (not saw_terminal and not finish_reason):
        raise StreamIncompleteError("上游模型连接意外中断，回复未能完整结束。可以重新发送尝试重试。")
