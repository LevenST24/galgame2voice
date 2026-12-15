"""Helper functions and constants for the OpenAI-compatible LLM adapter."""

import logging
import time
from typing import Any, Callable
import httpx

from galgame2voice.adapters.base import (
    ChatMessage,
    StreamRetryPolicy,
    TestResult,
    assert_safe_llm_url,
    content_text,
    is_html_response,
)
from galgame2voice.utils.error_diagnostics import WebpageEndpointError, format_provider_error
from galgame2voice.utils.http_client import is_local_or_lan_url
from galgame2voice.utils.logger import sanitize_error_detail
from galgame2voice.utils.provider_diagnostics import (
    get_provider_default_chat_model,
    resolve_preset_default_model_by_url,
)

logger = logging.getLogger("galgame2voice.adapters.llm.openai")

# Parameters that are valid for OpenAI but rejected by Google Gemini's
# OpenAI-compatible endpoint (generativelanguage.googleapis.com).
_GEMINI_UNSUPPORTED_PARAMS = frozenset({
    "frequency_penalty", "presence_penalty", "logit_bias",
    "logprobs", "top_logprobs", "n", "seed", "user",
})
_ZERO_DEFAULT_PENALTIES = frozenset({"frequency_penalty", "presence_penalty"})

_AUTH_ERROR_KEYWORDS: tuple[str, ...] = (
    "api key",
    "apikey",
    "unauthorized",
    "invalid key",
    "incorrect api key",
    "valid api key",
    "invalid-argument",
    "invalid_argument",
    "authentication",
)

_CHAT_COMPLETIONS_SUFFIX = "/chat/completions"

_OPENAI_STREAM_RETRY_POLICY = StreamRetryPolicy(
    auth_error_template="Authentication error ({status}): {body}",
    rate_limit_template="Rate limit exceeded ({status}): {body}",
    status_error_template="API returned status {status}: {body}",
    check_body_retry_delay=True,
    check_out_of_balance=True,
    log_prefix="Streaming",
)

_OPENAI_REASONING_PREFIXES = ("gpt-5", "gpt-6", "o1", "o3", "o4")
_OPENAI_NO_NONE_EFFORT_PREFIXES = ("gpt-6.1-sol", "gpt-6-astra")
_OPENAI_REASONING_REJECTED_PARAMS = ("temperature", "top_p", "logprobs", "top_logprobs")


def _strip_chat_completions_suffix(base_url: str) -> str:
    """Drop a pasted trailing /chat/completions, as the Anthropic adapter drops /messages."""
    url = base_url.rstrip("/")
    if url.lower().endswith(_CHAT_COMPLETIONS_SUFFIX):
        url = url[: -len(_CHAT_COMPLETIONS_SUFFIX)]
    return url


def _has_choices(resp: httpx.Response) -> bool:
    """A real chat completion: a JSON object with choices and no error."""
    try:
        data = resp.json()
    except ValueError:
        return False
    return isinstance(data, dict) and bool(data.get("choices")) and not data.get("error")


def _failed_test_result(
    diag: dict[str, Any],
    diag_guide: str,
    *,
    message: str,
    latency_ms: float | None,
    fallback_error: str | None = None,
    fallback_status: int | None = None,
) -> TestResult:
    status = diag.get("status_code")
    return TestResult(
        success=False,
        message=message,
        latency_ms=latency_ms,
        error_code=diag.get("error_code"),
        error=diag.get("error") if diag.get("error") is not None else fallback_error,
        diagnostic=diag_guide,
        status_code=status if status is not None else fallback_status,
    )


def build_openai_headers(api_key: str, extra_config: dict[str, Any]) -> dict[str, str]:
    """Constructs request headers including bearer auth and custom extra headers."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    custom_headers = extra_config.get("custom_headers")
    if isinstance(custom_headers, dict):
        headers.update(custom_headers)
    return headers


def filter_openai_payload_kwargs(kwargs: dict[str, Any], *, is_gemini: bool) -> dict[str, Any]:
    """Filters out kwargs that are internal or unsupported by the current provider."""
    _internal = {"client_override", "custom_headers", "timeout_s", "max_retries", "base_delay"}
    skip = _internal | (_GEMINI_UNSUPPORTED_PARAMS if is_gemini else frozenset())
    return {k: v for k, v in kwargs.items() if k not in skip}


def build_openai_payload(
    messages: list[ChatMessage],
    model: str,
    *,
    temperature: float = 1.0,
    stream: bool = False,
    extra: dict[str, Any] | None = None,
    default_reasoning_effort: str | None = None,
    reasoning_fields_fn: Callable[[str | None, str], dict[str, Any]] | None = None,
    is_gemini: bool = False,
) -> dict[str, Any]:
    """Formats chat messages and parameters into standard OpenAI completion payload."""
    payload: dict[str, Any] = {
        "model": model,
        "messages": [
            {
                "role": m.get("role") if isinstance(m, dict) else m.role,
                "content": m.get("content") if isinstance(m, dict) else m.content,
            }
            for m in messages
        ],
        "temperature": temperature,
    }
    if stream:
        payload["stream"] = True
    reasoning_effort = (extra or {}).get("reasoning_effort", default_reasoning_effort)
    if reasoning_fields_fn is not None:
        payload.update(reasoning_fields_fn(reasoning_effort, model))
    elif reasoning_effort is not None:
        payload["reasoning_effort"] = reasoning_effort
    if extra:
        for k, v in filter_openai_payload_kwargs(extra, is_gemini=is_gemini).items():
            # A zero penalty is the API default; omitting it lets relays that reject the field still work.
            if k in _ZERO_DEFAULT_PENALTIES and v == 0:
                continue
            if k != "reasoning_effort":
                payload[k] = v
    return payload


def extract_finish_reason(chunk: dict[str, Any]) -> str | None:
    """Extracts finish_reason from the first choice in a response or SSE chunk."""
    choices = chunk.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict) and choices[0].get("finish_reason"):
        return str(choices[0]["finish_reason"])
    return None


def parse_non_stream_json_reply(
    data: Any,
    body: str,
    status_code: int,
    on_finish_reason: Callable[[dict[str, Any]], Any] | None = None,
) -> tuple[str | None, str | None]:
    """Parses a non-streaming JSON chat completion reply into (content, finish_reason)."""
    choices = data.get("choices") if isinstance(data, dict) and not data.get("error") else None
    first = choices[0] if isinstance(choices, list) and choices else None
    message = first.get("message") if isinstance(first, dict) else None
    if not isinstance(first, dict) or not isinstance(message, dict):
        raise RuntimeError(f"API returned status {status_code}: {body}")
    if on_finish_reason is not None:
        on_finish_reason(data)
    content = content_text(message.get("content") or "")
    return (content or None), first.get("finish_reason")


def resolve_openai_test_model(
    model: str | None,
    *,
    default_model: str,
    extra_config: dict[str, Any],
    provider_id_attr: Any,
    base_url: str,
) -> str:
    """Resolves the test model: arg, then configured default, then preset/domain map, then OpenAI default."""
    if model and str(model).strip():
        return str(model).strip()
    openai_default = get_provider_default_chat_model("openai") or "gpt-6-luna"
    if default_model and default_model != openai_default:
        return default_model
    chat_model = extra_config.get("chat_model") or extra_config.get("model")
    if chat_model and str(chat_model).strip():
        return str(chat_model).strip()
    pid = extra_config.get("provider_id") or extra_config.get("provider_type") or provider_id_attr
    if pid:
        preset_model = get_provider_default_chat_model(str(pid))
        if preset_model:
            return preset_model
    return resolve_preset_default_model_by_url(base_url) or openai_default


def diagnose_openai_failure(
    provider_id: str | None,
    status_code: int | None,
    raw_error: Exception | str,
    *,
    api_key_configured: bool | None = None,
    log: logging.Logger | None = None,
) -> tuple[dict[str, Any], str]:
    """Formats provider error diagnostics and logs a sanitized warning."""
    diag = format_provider_error(
        provider_id=provider_id,
        status_code=status_code,
        raw_error=raw_error,
        api_key_configured=api_key_configured,
    )
    resolved_status = status_code if status_code is not None else diag.get("status_code")
    (log or logger).warning(
        "Provider connectivity check failed (provider=%s, status=%s): %s",
        provider_id or "openai",
        resolved_status,
        sanitize_error_detail(raw_error),
    )
    return diag, diag.get("diagnostic", "")


def is_openai_auth_error(status_code: int, resp_text: str) -> bool:
    """Returns True if the HTTP status/body indicates an authentication error."""
    if status_code in (401, 403):
        return True
    if status_code == 400:
        resp_lower = resp_text.lower()
        return any(kw in resp_lower for kw in _AUTH_ERROR_KEYWORDS)
    return False


async def probe_chat_fallback(
    client: httpx.AsyncClient,
    *,
    chat_url: str,
    base_url: str,
    test_model: str,
    headers: dict[str, str],
    provider_id: str | None,
    t0: float,
    max_tokens_key: str,
    reasoning_fields: dict[str, Any],
    api_key_configured: bool | None,
    log: logging.Logger | None = None,
) -> TestResult:
    """Fallback connectivity probe via 1-token chat completion when /models is unsupported."""
    chat_resp = await client.post(
        chat_url,
        json={
            "model": test_model,
            "messages": [{"role": "user", "content": "ping"}],
            max_tokens_key: 1,
            **reasoning_fields,
        },
        headers=headers,
    )
    latency_ms = round((time.perf_counter() - t0) * 1000, 2)
    chat_text = chat_resp.text or ""
    if chat_resp.status_code == 200 and _has_choices(chat_resp):
        return TestResult(
            success=True,
            message=f"Connected successfully to {base_url}",
            latency_ms=latency_ms,
            models=[test_model] if test_model else None,
        )

    webpage = chat_resp.status_code == 200 and is_html_response(chat_resp)
    diag, diag_guide = diagnose_openai_failure(
        provider_id,
        chat_resp.status_code,
        WebpageEndpointError(chat_url) if webpage else chat_text,
        api_key_configured=api_key_configured,
        log=log,
    )
    return _failed_test_result(
        diag,
        diag_guide,
        message=f"Provider test returned HTTP {chat_resp.status_code}: {diag_guide or chat_text[:200]}",
        latency_ms=latency_ms,
        fallback_error=f"HTTP {chat_resp.status_code}",
        fallback_status=chat_resp.status_code,
    )


async def run_openai_test_connection(
    *,
    endpoint_base_url: str,
    base_url: str,
    test_model: str,
    headers: dict[str, str],
    provider_id: str | None,
    allow_private: bool,
    max_tokens_key: str,
    reasoning_fields: dict[str, Any],
    api_key_configured: bool | None,
    client_factory: Callable[..., Any],
    log: logging.Logger | None = None,
) -> TestResult:
    """Executes /models connectivity check with auth detection and chat fallback."""
    t0 = time.perf_counter()
    url = f"{endpoint_base_url}/models"
    await assert_safe_llm_url(url, allow_private=allow_private)

    async with client_factory(timeout=10.0, trust_env=not is_local_or_lan_url(url)) as client:
        try:
            resp = await client.get(url, headers=headers)
            latency_ms = round((time.perf_counter() - t0) * 1000, 2)
            resp_text = resp.text or ""
            if resp.status_code == 200:
                models = []
                try:
                    data = resp.json()
                    models = [m["id"] for m in data.get("data", []) if "id" in m]
                except (ValueError, KeyError, TypeError):
                    pass
                if not models and test_model:
                    return await probe_chat_fallback(
                        client,
                        chat_url=f"{endpoint_base_url}/chat/completions",
                        base_url=base_url,
                        test_model=test_model,
                        headers=headers,
                        provider_id=provider_id,
                        t0=t0,
                        max_tokens_key=max_tokens_key,
                        reasoning_fields=reasoning_fields,
                        api_key_configured=api_key_configured,
                        log=log,
                    )
                return TestResult(
                    success=True,
                    message=f"Connected successfully to {base_url}",
                    latency_ms=latency_ms,
                    models=models if models else None,
                )
            if is_openai_auth_error(resp.status_code, resp_text):
                diag, diag_guide = diagnose_openai_failure(
                    provider_id,
                    resp.status_code,
                    resp_text,
                    api_key_configured=api_key_configured,
                    log=log,
                )
                return _failed_test_result(
                    diag,
                    diag_guide,
                    message=f"Authentication failed ({resp.status_code}): {diag_guide or 'Invalid credentials'}",
                    latency_ms=latency_ms,
                    fallback_error="Authentication failed",
                    fallback_status=resp.status_code,
                )
            return await probe_chat_fallback(
                client,
                chat_url=f"{endpoint_base_url}/chat/completions",
                base_url=base_url,
                test_model=test_model,
                headers=headers,
                provider_id=provider_id,
                t0=t0,
                max_tokens_key=max_tokens_key,
                reasoning_fields=reasoning_fields,
                api_key_configured=api_key_configured,
                log=log,
            )
        except Exception as exc:
            latency_ms = round((time.perf_counter() - t0) * 1000, 2)
            diag, diag_guide = diagnose_openai_failure(
                provider_id,
                getattr(exc, "status_code", None),
                exc,
                api_key_configured=api_key_configured,
                log=log,
            )
            return _failed_test_result(
                diag,
                diag_guide,
                message=f"Connection error: {type(exc).__name__} - {sanitize_error_detail(exc)}",
                latency_ms=latency_ms,
                fallback_error=type(exc).__name__,
            )
