"""
Base abstract interfaces and common data models for LLM and STT adapters in galgame2voice.
"""

import contextlib
from abc import ABC, abstractmethod
import asyncio
from dataclasses import dataclass
import datetime
import email.utils
import logging
import random
import re
from typing import AsyncIterator, Any, Callable
import httpx
from pydantic import BaseModel, Field

from galgame2voice.adapters.sse_stream import (  # noqa: E501
    _extract_sse_data as _extract_sse_data, _flush_sse_data_buffer as _flush_sse_data_buffer, _has_reasoning_text as _has_reasoning_text, _has_thinking_part as _has_thinking_part,
    _is_typed_part as _is_typed_part, _notify_stream_progress as _notify_stream_progress, _parse_and_extract_token as _parse_and_extract_token, _progress_stage as _progress_stage,
    aclose_stream_context as aclose_stream_context, bind_stream_progress_hook as bind_stream_progress_hook, content_text as content_text, extract_stream_token as extract_stream_token,
    is_html_response as is_html_response, is_json_response as is_json_response, iter_text_lines as iter_text_lines, parse_sse_lines as parse_sse_lines,
    bind_stream_usage as bind_stream_usage, notify_retry_wait as notify_retry_wait, reset_stream_usage as reset_stream_usage,
    reset_stream_progress_hook as reset_stream_progress_hook, validate_stream_completion as validate_stream_completion,
)
from galgame2voice.utils.error_diagnostics import (
    RateLimitedError,
    WebpageEndpointError,
    is_out_of_balance,
    refused_by_local_service,
    retry_delay_from_body,
)
from galgame2voice.utils.http_client import is_local_or_lan_url

logger = logging.getLogger("galgame2voice.adapters.base")

# HTTP status codes that indicate transient failure and can be retried with exponential backoff
# (529 is Anthropic's overloaded_error)
TRANSIENT_STATUS_CODES: set[int] = {408, 429, 500, 502, 503, 504, 529}

# Network-level exceptions that indicate transient transport issues
TRANSIENT_NETWORK_EXCEPTIONS = (
    httpx.ConnectTimeout,
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.PoolTimeout,
    httpx.ConnectError,
    httpx.RemoteProtocolError,
    httpx.NetworkError,
    httpx.RequestError,
    asyncio.TimeoutError,
    ConnectionResetError,
    ConnectionError,
)

# Streaming chat waits this long for the next byte. A local model loading its weights or a
# relay holding a reasoning model's reply can stay silent for minutes; the timeout message must
# still reach the page before the browser stops waiting (frontend/src/ai.js idleTimeoutMs).
STREAM_READ_TIMEOUT_S = 110.0


def stream_request_timeout(timeout_s: float | None = None) -> httpx.Timeout:
    """Per-request timeout for a streaming chat call; an explicit timeout_s keeps its flat meaning."""
    if timeout_s is not None:
        return httpx.Timeout(timeout_s)
    return httpx.Timeout(connect=10.0, read=STREAM_READ_TIMEOUT_S, write=30.0, pool=30.0)


def should_retry_network_error(exc: BaseException, url: str | None = None) -> bool:
    """Whether a request that failed on the network is worth sending again.

    A read timeout means the provider has the request and is still working on it: sending it
    again only pays for the same reply again and outlasts the browser's wait. A refused connection
    on this machine or the LAN means nothing is listening there: retrying only holds back the
    "service not running" explanation by the length of the backoff, about 16 seconds.
    """
    if isinstance(exc, httpx.ReadTimeout):
        return False
    return url is None or not refused_by_local_service(exc, url)


def parse_retry_after(headers: Any | None) -> float | None:
    """
    Extracts and parses Retry-After header (seconds or RFC HTTP date).
    Returns non-negative delay in seconds, or None if missing or unparseable.
    """
    if not headers:
        return None
    val = None
    if hasattr(headers, "get"):
        val = headers.get("retry-after") or headers.get("Retry-After")
    if not val:
        return None
    try:
        return max(0.0, float(val))
    except (ValueError, TypeError):
        try:
            retry_date = email.utils.parsedate_to_datetime(str(val))
            now = datetime.datetime.now(datetime.timezone.utc)
            delta = (retry_date - now).total_seconds()
            return max(0.0, delta)
        except Exception:
            return None


def calculate_backoff_delay(
    attempt: int,
    base_delay: float = 1.0,
    retry_after: float | None = None,
    max_delay: float = 60.0,
    jitter_min: float = 0.1,
    jitter_max: float = 0.4,
) -> float:
    """
    Calculates backoff delay using exponential scaling and jitter.
    If retry_after is present and positive, respects it with added jitter up to max_delay.
    """
    jitter = random.uniform(jitter_min, jitter_max)
    if retry_after is not None and retry_after > 0:
        return min(max_delay, retry_after + jitter)
    exp_backoff = min(10.0, base_delay * (2 ** attempt))
    return min(max_delay, exp_backoff + jitter)


# The page stops waiting for a silent reply after idleTimeoutMs (frontend/src/ai.js, 120 s).
# A provider asking for a longer wait than this, or retries adding up past the total, are
# reported at once so the player sees the rate-limit hint instead of a reply timeout.
MAX_RETRY_AFTER_WAIT_S = 20.0
MAX_TOTAL_RETRY_WAIT_S = 100.0


def retry_wait_outlasts_page(retry_after: float | None, total_wait_s: float) -> bool:
    """True when a streaming retry should not sleep: the provider asks too long, or the waits add up too far."""
    return (retry_after is not None and retry_after > MAX_RETRY_AFTER_WAIT_S) or total_wait_s > MAX_TOTAL_RETRY_WAIT_S


async def assert_safe_llm_url(url: str, *, allow_private: bool = False) -> None:
    """Runs SSRF/DNS-rebinding preflight for an LLM endpoint URL."""
    from galgame2voice.security import url_guard

    await url_guard.assert_llm_url_safe(url, allow_private=allow_private)


def get_llm_http_client(
    url: str,
    *,
    get_shared: Callable[..., Any],
    factory: Callable[..., Any],
) -> Any:
    """Returns a shared async HTTP client, bypassing ambient proxies for local/LAN URLs."""
    if is_local_or_lan_url(url):
        return get_shared(factory=factory, trust_env=False)
    return get_shared(factory=factory)


@dataclass(frozen=True)
class StreamRetryPolicy:
    """Provider-specific error formatting and 429 inspection rules for retried HTTP calls."""

    auth_error_template: str = "Authentication error ({status}): {body}"
    rate_limit_template: str = "Rate limit exceeded ({status}): {body}"
    status_error_template: str = "API returned status {status}: {body}"
    check_body_retry_delay: bool = False
    check_out_of_balance: bool = False
    log_prefix: str = "Streaming"


_DEFAULT_STREAM_RETRY_POLICY = StreamRetryPolicy()


async def _read_error_body_and_close(response: Any, stream_ctx: Any) -> str:
    try:
        error_body = await response.aread()
    finally:
        await aclose_stream_context(stream_ctx)
    return error_body.decode("utf-8", errors="ignore")


async def _sleep_before_retry(
    log: logging.Logger,
    message: str,
    *args: Any,
    delay: float,
) -> None:
    log.warning(message, *args, delay)
    notify_retry_wait()
    await asyncio.sleep(delay)


async def _handle_stream_http_error(
    response: Any,
    stream_ctx: Any,
    *,
    url: str,
    attempt: int,
    attempts: int,
    base_delay: float,
    retry_wait_s: float,
    policy: StreamRetryPolicy,
    log: logging.Logger,
) -> float:
    """Reads and classifies a non-200 streaming HTTP response; returns next sleep delay or raises."""
    body_text = await _read_error_body_and_close(response, stream_ctx)
    status = response.status_code
    if status in (401, 403):
        raise ValueError(policy.auth_error_template.format(status=status, body=body_text))
    if status not in TRANSIENT_STATUS_CODES:
        raise RuntimeError(policy.status_error_template.format(status=status, body=body_text))

    retry_after = parse_retry_after(response.headers) or (
        retry_delay_from_body(body_text) if policy.check_body_retry_delay else None
    )
    out_of_balance = policy.check_out_of_balance and status == 429 and is_out_of_balance(body_text)
    delay = calculate_backoff_delay(attempt, base_delay, retry_after)
    if (
        attempt < attempts
        and not out_of_balance
        and not retry_wait_outlasts_page(retry_after, retry_wait_s + delay)
    ):
        await _sleep_before_retry(
            log,
            "%s endpoint %s returned HTTP %d. Retrying (%d/%d) in %.2fs...",
            policy.log_prefix,
            url,
            status,
            attempt + 1,
            attempts,
            delay=delay,
        )
        return delay
    if status == 429:
        raise RateLimitedError(
            policy.rate_limit_template.format(status=status, body=body_text),
            retry_after_s=retry_after,
        )
    raise RuntimeError(policy.status_error_template.format(status=status, body=body_text))


async def post_json_with_retry(
    *,
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: float | httpx.Timeout,
    allow_private: bool,
    max_retries: int,
    base_delay: float,
    get_client: Callable[[], Any],
    policy: StreamRetryPolicy = _DEFAULT_STREAM_RETRY_POLICY,
    log: logging.Logger = logger,
) -> Any:
    """Executes a non-streaming JSON POST with per-attempt SSRF preflight and backoff retries."""
    attempts = max(0, max_retries)
    for attempt in range(attempts + 1):
        await assert_safe_llm_url(url, allow_private=allow_private)
        try:
            resp = await get_client().post(url, json=payload, headers=headers, timeout=timeout)
        except TRANSIENT_NETWORK_EXCEPTIONS as exc:
            if attempt < attempts:
                delay = calculate_backoff_delay(attempt, base_delay)
                await _sleep_before_retry(
                    log,
                    "Transient network error connecting to %s (%s: %s). Retrying (%d/%d) in %.2fs...",
                    url, type(exc).__name__, exc, attempt + 1, attempts,
                    delay=delay,
                )
                continue
            raise RuntimeError(f"Network error connecting to {url}: {exc}") from exc

        if resp.status_code in (401, 403):
            raise ValueError(policy.auth_error_template.format(status=resp.status_code, body=resp.text))
        if resp.status_code in TRANSIENT_STATUS_CODES and attempt < attempts:
            delay = calculate_backoff_delay(attempt, base_delay, parse_retry_after(resp.headers))
            await _sleep_before_retry(
                log,
                "%s returned HTTP %d. Retrying (%d/%d) in %.2fs...",
                policy.log_prefix, resp.status_code, attempt + 1, attempts,
                delay=delay,
            )
            continue
        if resp.status_code != 200:
            raise RuntimeError(policy.status_error_template.format(status=resp.status_code, body=resp.text))
        if is_html_response(resp):
            raise WebpageEndpointError(url)
        return resp
    raise RuntimeError("Max retries exceeded without a response")


async def stream_llm_with_retry(
    *,
    url: str,
    payload: dict[str, Any],
    headers: dict[str, str],
    timeout: httpx.Timeout,
    allow_private: bool,
    max_retries: int,
    base_delay: float,
    get_client: Callable[[], Any],
    parse_json_reply: Callable[[Any, str, int], tuple[str | None, str | None]],
    consume_sse: Callable[[AsyncIterator[str]], AsyncIterator[str]],
    policy: StreamRetryPolicy = _DEFAULT_STREAM_RETRY_POLICY,
    log: logging.Logger = logger,
) -> AsyncIterator[str]:
    """Streams an LLM HTTP POST response with per-attempt SSRF preflight and bounded retries."""
    attempts = max(0, max_retries)
    retry_wait_s = 0.0
    for attempt in range(attempts + 1):
        await assert_safe_llm_url(url, allow_private=allow_private)
        stream_ctx = None
        try:
            stream_ctx = get_client().stream("POST", url, json=payload, headers=headers, timeout=timeout)
            response = await stream_ctx.__aenter__()
        except TRANSIENT_NETWORK_EXCEPTIONS as exc:
            await aclose_stream_context(stream_ctx)
            if attempt < attempts and should_retry_network_error(exc, url):
                delay = calculate_backoff_delay(attempt, base_delay)
                await _sleep_before_retry(
                    log,
                    "Streaming connection error to %s (%s). Retrying (%d/%d) in %.2fs...",
                    url, exc, attempt + 1, attempts,
                    delay=delay,
                )
                continue
            raise RuntimeError(f"Streaming request failed to {url}: {exc}") from exc
        except BaseException:
            await aclose_stream_context(stream_ctx)
            raise

        if response.status_code != 200:
            retry_wait_s += await _handle_stream_http_error(
                response,
                stream_ctx,
                url=url,
                attempt=attempt,
                attempts=attempts,
                base_delay=base_delay,
                retry_wait_s=retry_wait_s,
                policy=policy,
                log=log,
            )
            continue

        if is_html_response(response):
            await aclose_stream_context(stream_ctx)
            raise WebpageEndpointError(url)

        yielded_any = False
        try:
            if is_json_response(response):
                # Some relays ignore stream:true and send one JSON body: an error, or the whole reply.
                body = (await response.aread()).decode("utf-8", errors="ignore")
                await aclose_stream_context(stream_ctx)
                stream_ctx = None
                try:
                    data = response.json()
                except ValueError:
                    lines: AsyncIterator[str] = iter_text_lines(body)
                else:
                    content, finish_reason = parse_json_reply(data, body, response.status_code)
                    if content:
                        yielded_any = True
                        yield content
                    validate_stream_completion(yielded_any=yielded_any, saw_terminal=True, finish_reason=finish_reason)
                    return
            else:
                lines = response.aiter_lines()

            tokens = consume_sse(lines)
            async with contextlib.aclosing(tokens):
                async for token in tokens:
                    yielded_any = True
                    yield token
            return
        except TRANSIENT_NETWORK_EXCEPTIONS as exc:
            if not yielded_any and attempt < attempts and should_retry_network_error(exc, url):
                delay = calculate_backoff_delay(attempt, base_delay)
                await _sleep_before_retry(
                    log,
                    "%s read error from %s (%s). Retrying (%d/%d) in %.2fs...",
                    policy.log_prefix, url, exc, attempt + 1, attempts,
                    delay=delay,
                )
                continue
            raise RuntimeError(f"Streaming request failed to {url}: {exc}") from exc
        finally:
            await aclose_stream_context(stream_ctx)



class ChatMessage(BaseModel):
    """Normalized chat message structure."""
    role: str = Field(..., description="Message role: 'system', 'user', or 'assistant'")
    content: str = Field(..., description="Message text content")
    stable_chars: int = Field(
        default=0, exclude=True, description="How much of the start of content stays the same on the next turn"
    )
    picture: str = Field(default="", exclude=True, description="Name of the stored picture sent along with content")


class LLMResponse(BaseModel):
    """Normalized LLM completion response."""
    content: str = Field(..., description="Generated text content")
    usage: dict[str, Any] | None = Field(default=None, description="Token usage statistics")


class TestResult(BaseModel):
    """Result of provider connectivity, authentication, and latency testing."""
    __test__ = False  # Avoid pytest test collector discovery
    success: bool = Field(..., description="Whether connection and auth succeeded")
    message: str = Field(..., description="Informative status message or error details")
    latency_ms: float | None = Field(default=None, description="Round-trip latency in milliseconds")
    models: list[str] | None = Field(default=None, description="Discovered available models")
    error_code: str | None = Field(default=None, description="Structured error classification code")
    error: str | None = Field(default=None, description="Error classification")
    diagnostic: str | None = Field(default=None, description="User-friendly Chinese troubleshooting guidance")
    status_code: int | None = Field(default=None, description="HTTP status code from probe")


class MissingApiKeyError(ValueError):
    """Raised before any request when a provider that requires an API key has none configured."""

    def __init__(self) -> None:
        super().__init__("Authentication error: API key is not configured")


REASONING_EFFORT_LEVELS = frozenset({"none", "low", "medium", "high"})


def configured_reasoning_effort(adapter: object) -> str | None:
    """Returns the adapter's reasoning effort when it is a known level, else None."""
    value = getattr(adapter, "reasoning_effort", None)
    return value if isinstance(value, str) and value in REASONING_EFFORT_LEVELS else None


# Copied along with a key: quotes and zero-width characters anywhere, a "Bearer " prefix, whitespace.
_API_KEY_JUNK_RE = re.compile("[\"'\u201c\u201d\u2018\u2019\u200b-\u200d\ufeff]")
_BEARER_PREFIX_RE = re.compile(r"^\s*bearer\s+", re.IGNORECASE)


def clean_api_key(api_key: str | None) -> str:
    """Drop what gets pasted along with an API key, so the stored and sent key is the key itself."""
    key = _API_KEY_JUNK_RE.sub("", str(api_key or ""))
    return "".join(_BEARER_PREFIX_RE.sub("", key, count=1).split())


# Copied along with an address or model name from a doc page or chat app: zero-width characters.
_ZERO_WIDTH_RE = re.compile("[\u200b-\u200d\u2060\ufeff]")


def clean_base_url(base_url: str | None) -> str:
    """Drop invisible zero-width characters, then surrounding whitespace, from a pasted base URL."""
    return _ZERO_WIDTH_RE.sub("", str(base_url or "")).strip()


def clean_model_name(model: str | None) -> str:
    """Drop invisible zero-width characters, then surrounding whitespace, from a pasted model name."""
    return _ZERO_WIDTH_RE.sub("", str(model or "")).strip()


def has_invalid_api_key_chars(api_key: str | None) -> bool:
    """Returns True when a cleaned API key still contains non-ASCII or control characters."""
    return any(ord(ch) < 32 or ord(ch) >= 127 for ch in str(api_key or ""))


class BaseLLMAdapter(ABC):
    """
    Abstract Base Class for Large Language Model Adapters.
    Provides standard unified interface for streaming chat,
    connection testing, and model discovery.
    """

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.openai.com/v1",
        **kwargs: Any,
    ):
        self.api_key = clean_api_key(api_key)
        self.base_url = clean_base_url(base_url).rstrip("/")
        self.extra_config: dict[str, Any] = kwargs
        self.reasoning_effort: str | None = kwargs.get("reasoning_effort")
        self.last_finish_reason: str | None = None

    @property
    def api_key_configured(self) -> bool:
        return bool(self.api_key)

    @property
    def _allow_private(self) -> bool:
        return bool(self.extra_config.get("allow_private", False))

    def _validate_credentials(self) -> None:
        """Validates that an API key is present."""
        if not self.api_key:
            raise MissingApiKeyError()

    def _resolve_retry_config(
        self,
        kwargs: dict[str, Any],
        *,
        default_base_delay: float = 1.0,
    ) -> tuple[int, float]:
        max_retries = int(kwargs.get("max_retries", self.extra_config.get("max_retries", 3)))
        base_delay = float(kwargs.get("base_delay", self.extra_config.get("base_delay", default_base_delay)))
        return max_retries, base_delay

    @abstractmethod
    def stream_chat(
        self,
        messages: list[ChatMessage],
        model: str,
        temperature: float = 1.0,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        """
        Asynchronously streams incremental text delta tokens.
        """

    @abstractmethod
    async def test_connection(self, model: str | None = None) -> TestResult:
        """
        Verifies API credentials and measures endpoint latency.
        """

    @abstractmethod
    async def list_models(self) -> list[str]:
        """
        Discovers supported or available model IDs from provider endpoint.
        """

