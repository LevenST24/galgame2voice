"""
OpenAI-compatible LLM Adapter implementation for galgame2voice.
Supports standard OpenAI REST endpoints, streaming SSE parsing, connection testing, and model discovery.
"""

import contextlib
import asyncio
import logging
import time
from typing import Any, AsyncIterator, Callable
import httpx

from galgame2voice.adapters.base import (
    BaseLLMAdapter,
    ChatMessage,
    StreamRetryPolicy,
    TestResult,
    TRANSIENT_STATUS_CODES,
    assert_safe_llm_url,
    calculate_backoff_delay,
    content_text,
    get_llm_http_client,
    is_html_response,
    iter_text_lines,
    parse_retry_after,
    parse_sse_lines,
    stream_llm_with_retry,
    stream_request_timeout,
    validate_stream_completion,
)
from galgame2voice.services.pictures import read_picture
from galgame2voice.utils.error_diagnostics import WebpageEndpointError, format_provider_error
from galgame2voice.utils.http_client import create_async_client, get_shared_async_client, is_local_or_lan_url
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


def _message_content(message: ChatMessage) -> str | list[dict[str, Any]]:
    """The text alone, or the picture followed by the text."""
    picture = read_picture(message.picture) if message.picture else None
    if picture is None:
        return message.content
    return [
        {"type": "image_url", "image_url": {"url": f"data:{picture[0]};base64,{picture[1]}"}},
        {"type": "text", "text": message.content},
    ]


class OpenAICompatibleLLMAdapter(BaseLLMAdapter):
    """
    Adapter for OpenAI and OpenAI-compatible API providers (DeepSeek, Groq, Qwen, GLM, etc.).
    """

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.openai.com/v1",
        client_override: Any | None = None,
        default_model: str | None = None,
        **kwargs: Any,
    ):
        super().__init__(api_key=api_key, base_url=base_url, **kwargs)
        self.mock_server = client_override
        self.last_finish_reason: str | None = None
        self.default_model = default_model or kwargs.get("chat_model") or kwargs.get("model")

    def _endpoint_base_url(self) -> str:
        return _strip_chat_completions_suffix(self.base_url)

    def _record_finish_reason(self, chunk: dict[str, Any]) -> str | None:
        choices = chunk.get("choices")
        if isinstance(choices, list) and choices and isinstance(choices[0], dict) and choices[0].get("finish_reason"):
            reason = str(choices[0]["finish_reason"])
            self.last_finish_reason = reason
            return reason
        return None

    def _resolve_test_model(self, model: str | None = None) -> str:
        """Resolves the test model: arg, then configured default, then preset/domain map, then OpenAI default."""
        if model and str(model).strip():
            return str(model).strip()
        openai_default = get_provider_default_chat_model("openai") or "gpt-6-luna"
        default_model = str(getattr(self, "default_model", "") or "").strip()
        if default_model and default_model != openai_default:
            return default_model
        chat_model = self.extra_config.get("chat_model") or self.extra_config.get("model")
        if chat_model and str(chat_model).strip():
            return str(chat_model).strip()
        pid = self.extra_config.get("provider_id") or self.extra_config.get("provider_type") or getattr(self, "provider_id", None)
        if pid:
            preset_model = get_provider_default_chat_model(str(pid))
            if preset_model:
                return preset_model
        return resolve_preset_default_model_by_url(self.base_url) or openai_default

    def _get_headers(self) -> dict[str, str]:
        """Constructs request headers including bearer auth and custom extra headers."""
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        custom_headers = self.extra_config.get("custom_headers")
        if isinstance(custom_headers, dict):
            headers.update(custom_headers)
        return headers

    @property
    def _is_gemini(self) -> bool:
        """Returns True if base_url points to Google Gemini's OpenAI-compat endpoint."""
        return "googleapis.com" in (self.base_url or "")

    @property
    def _usage_on_request(self) -> bool:
        """Whether the provider reports a stream's token usage only when asked to, and is known to take the question.

        Others report it unasked or may refuse the field, so they are left alone.
        """
        return self._is_gemini or "api.openai.com" in (self.base_url or "")

    def _filter_payload_kwargs(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        """Filters out kwargs that are internal or unsupported by the current provider."""
        _INTERNAL = {"client_override", "custom_headers", "timeout_s", "max_retries", "base_delay"}
        skip = _INTERNAL | (_GEMINI_UNSUPPORTED_PARAMS if self._is_gemini else frozenset())
        return {k: v for k, v in kwargs.items() if k not in skip}

    def _reasoning_fields(self, effort: str | None, model: str) -> dict[str, Any]:
        if effort is None:
            return {}
        return {"reasoning_effort": effort}

    def _build_payload(
        self,
        messages: list[ChatMessage],
        model: str,
        temperature: float = 1.0,
        stream: bool = False,
        extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Formats chat messages and parameters into standard OpenAI completion payload."""
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {
                    "role": m.get("role") if isinstance(m, dict) else m.role,
                    "content": m.get("content") if isinstance(m, dict) else _message_content(m),
                }
                for m in messages
            ],
            "temperature": temperature,
        }
        if stream:
            payload["stream"] = True
            if self._usage_on_request:
                payload["stream_options"] = {"include_usage": True}
        reasoning_effort = (extra or {}).get("reasoning_effort", self.reasoning_effort)
        payload.update(self._reasoning_fields(reasoning_effort, model))
        if extra:
            for k, v in self._filter_payload_kwargs(extra).items():
                # A zero penalty is the API default; omitting it lets relays that reject the field still work.
                if k in _ZERO_DEFAULT_PENALTIES and v == 0:
                    continue
                if k != "reasoning_effort":
                    payload[k] = v
        return payload

    def _parse_non_stream_json_reply(self, data: Any, body: str, status_code: int) -> tuple[str | None, str | None]:
        choices = data.get("choices") if isinstance(data, dict) and not data.get("error") else None
        first = choices[0] if isinstance(choices, list) and choices else None
        message = first.get("message") if isinstance(first, dict) else None
        if not isinstance(first, dict) or not isinstance(message, dict):
            raise RuntimeError(f"API returned status {status_code}: {body}")
        self._record_finish_reason(data)
        content = content_text(message.get("content") or "")
        return (content or None), first.get("finish_reason")

    async def _consume_sse_stream(self, lines_iter: AsyncIterator[str]) -> AsyncIterator[str]:
        saw_done = False
        local_finish_reason: str | None = None

        def _on_done() -> None:
            nonlocal saw_done
            saw_done = True

        def _on_chunk(chunk: dict[str, Any]) -> None:
            nonlocal local_finish_reason
            reason = self._record_finish_reason(chunk)
            if reason:
                local_finish_reason = reason

        yielded_any = False
        async for token in parse_sse_lines(lines_iter, _on_chunk, _on_done):
            yielded_any = True
            yield token

        validate_stream_completion(
            yielded_any=yielded_any,
            saw_terminal=saw_done,
            finish_reason=local_finish_reason,
        )

    async def _stream_chat_mock(
        self,
        messages: list[ChatMessage],
        model: str,
        temperature: float,
        max_retries: int,
        base_delay: float,
        kwargs: dict[str, Any],
    ) -> AsyncIterator[str]:
        """Executes streaming completion against test mock server with retry logic."""
        mock_server = self.mock_server
        if mock_server is None:
            raise RuntimeError("Mock server is not configured")
        for attempt in range(max_retries + 1):
            resp = await mock_server.handle_chat_completion(
                self._build_payload(messages, model, temperature=temperature, stream=True, extra=kwargs),
                headers={"authorization": f"Bearer {self.api_key}"},
            )
            if resp.status_code in (401, 403):
                raise ValueError(f"Authentication error: {resp.text}")
            if resp.status_code in TRANSIENT_STATUS_CODES:
                if attempt < max_retries:
                    retry_after = parse_retry_after(getattr(resp, "headers", None))
                    delay = calculate_backoff_delay(attempt, base_delay, retry_after)
                    await asyncio.sleep(delay)
                    continue
                if resp.status_code == 429:
                    raise RuntimeError(f"Rate limit exceeded (429): {resp.text}")
                raise RuntimeError(f"API returned status {resp.status_code}: {resp.text}")
            if resp.status_code != 200:
                raise RuntimeError(f"API returned status {resp.status_code}: {resp.text}")

            async for token in parse_sse_lines(iter_text_lines(resp.text), self._record_finish_reason):
                yield token
            return

    @staticmethod
    def _http_client_for(url: str) -> Any:
        return get_llm_http_client(url, get_shared=get_shared_async_client, factory=create_async_client)

    async def _route_stream_request(
        self, url: str, payload: dict[str, Any], headers: dict[str, str],
    ) -> tuple[str, dict[str, Any], Callable[[AsyncIterator[str]], AsyncIterator[str]]]:
        """Where a streaming reply is asked for, with what body, and how it is read."""
        return url, payload, self._consume_sse_stream

    async def stream_chat(
        self,
        messages: list[ChatMessage],
        model: str,
        temperature: float = 1.0,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        """
        Asynchronously streams text tokens via Server-Sent Events (SSE) with retries.
        """
        self.last_finish_reason = None
        client_override = kwargs.get("client_override")
        if client_override is not None:
            # Client provided by caller (e.g. test mock); execute directly without retry loop
            resp = await client_override.post(
                f"{self._endpoint_base_url()}/chat/completions",
                json=self._build_payload(messages, model, temperature=temperature, stream=True, extra=kwargs),
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
            if resp.status_code in TRANSIENT_STATUS_CODES:
                if resp.status_code == 429:
                    raise RuntimeError(f"Rate limit exceeded (429): {resp.text}")
                raise RuntimeError(f"API returned status {resp.status_code}: {resp.text}")
            if resp.status_code != 200:
                raise RuntimeError(f"API returned status {resp.status_code}: {resp.text}")

            async for token in parse_sse_lines(iter_text_lines(resp.text), self._record_finish_reason):
                yield token
            return

        self._validate_credentials()
        max_retries, base_delay = self._resolve_retry_config(
            kwargs,
            default_base_delay=0.01 if self.mock_server else 1.0,
        )

        # Handle mock server for test environments
        if self.mock_server:
            async for token in self._stream_chat_mock(
                messages=messages,
                model=model,
                temperature=temperature,
                max_retries=max_retries,
                base_delay=base_delay,
                kwargs=kwargs,
            ):
                yield token
            return

        url = f"{self._endpoint_base_url()}/chat/completions"
        payload = self._build_payload(messages, model, temperature=temperature, stream=True, extra=kwargs)
        timeout_s = self.extra_config.get("timeout_s", kwargs.get("timeout_s"))
        timeout = stream_request_timeout(None if timeout_s is None else float(timeout_s))
        headers = self._get_headers()
        headers["Accept"] = "text/event-stream"
        url, payload, consume_sse = await self._route_stream_request(url, payload, headers)

        token_stream = stream_llm_with_retry(
            url=url,
            payload=payload,
            headers=headers,
            timeout=timeout,
            allow_private=self._allow_private,
            max_retries=max_retries,
            base_delay=base_delay,
            get_client=lambda: self._http_client_for(url),
            parse_json_reply=self._parse_non_stream_json_reply,
            consume_sse=consume_sse,
            policy=_OPENAI_STREAM_RETRY_POLICY,
            log=logger,
        )
        async with contextlib.aclosing(token_stream):
            async for token in token_stream:
                yield token

    @staticmethod
    def _diagnose_failure(
        provider_id: str | None,
        status_code: int | None,
        raw_error: Exception | str,
        *,
        api_key_configured: bool | None = None,
    ) -> tuple[dict[str, Any], str]:
        diag = format_provider_error(
            provider_id=provider_id,
            status_code=status_code,
            raw_error=raw_error,
            api_key_configured=api_key_configured,
        )
        resolved_status = status_code if status_code is not None else diag.get("status_code")
        logger.warning(
            "Provider connectivity check failed (provider=%s, status=%s): %s",
            provider_id or "openai",
            resolved_status,
            sanitize_error_detail(raw_error),
        )
        return diag, diag.get("diagnostic", "")

    _MAX_TOKENS_KEY = "max_tokens"

    async def _probe_chat_fallback(
        self,
        client: httpx.AsyncClient,
        test_model: str,
        headers: dict[str, str],
        provider_id: str | None,
        t0: float,
    ) -> TestResult:
        """Fallback connectivity probe via 1-token chat completion when /models is unsupported."""
        chat_url = f"{self._endpoint_base_url()}/chat/completions"
        chat_resp = await client.post(
            chat_url,
            json={
                "model": test_model, "messages": [{"role": "user", "content": "ping"}], self._MAX_TOKENS_KEY: 1,
                **self._reasoning_fields(self.reasoning_effort, test_model),
            },
            headers=headers,
        )
        latency_ms = round((time.perf_counter() - t0) * 1000, 2)
        chat_text = chat_resp.text or ""
        if chat_resp.status_code == 200 and _has_choices(chat_resp):
            return TestResult(
                success=True,
                message=f"Connected successfully to {self.base_url}",
                latency_ms=latency_ms,
                models=[test_model] if test_model else None,
            )

        webpage = chat_resp.status_code == 200 and is_html_response(chat_resp)
        diag, diag_guide = self._diagnose_failure(
            provider_id,
            chat_resp.status_code,
            WebpageEndpointError(chat_url) if webpage else chat_text,
            api_key_configured=self.api_key_configured,
        )
        return _failed_test_result(
            diag,
            diag_guide,
            message=f"Provider test returned HTTP {chat_resp.status_code}: {diag_guide or chat_text[:200]}",
            latency_ms=latency_ms,
            fallback_error=f"HTTP {chat_resp.status_code}",
            fallback_status=chat_resp.status_code,
        )

    async def test_connection(self, model: str | None = None) -> TestResult:
        """
        Tests connectivity and validates API credentials against the provider.
        """
        provider_id = (
            self.extra_config.get("provider_id")
            or self.extra_config.get("provider_type")
            or getattr(self, "provider_id", None)
        )
        if not self.api_key:
            diag, diag_guide = self._diagnose_failure(
                provider_id,
                None,
                "Authentication failed: API key is not configured",
                api_key_configured=False,
            )
            return _failed_test_result(
                diag,
                diag_guide,
                message="Authentication failed: Invalid API key",
                latency_ms=None,
            )

        if self.mock_server:
            if self.mock_server.force_error_code:
                return TestResult(
                    success=False,
                    message=f"Mocked error ({self.mock_server.force_error_code}): {self.mock_server.force_error_message}",
                    latency_ms=None,
                )
            return TestResult(
                success=True,
                message=f"Connected successfully to {self.base_url}",
                latency_ms=35.0,
                models=self.mock_server.simulated_models,
            )

        t0 = time.perf_counter()
        test_model = self._resolve_test_model(model)
        url = f"{self._endpoint_base_url()}/models"
        await assert_safe_llm_url(url, allow_private=self._allow_private)
        headers = self._get_headers()

        async with create_async_client(timeout=10.0, trust_env=not is_local_or_lan_url(url)) as client:
            try:
                resp = await client.get(url, headers=headers)
                latency_ms = round((time.perf_counter() - t0) * 1000, 2)
                resp_text = resp.text or ""
                resp_lower = resp_text.lower()

                # Intercept HTTP 400 auth errors: xAI returns 400 with "Incorrect API key provided"
                # and Gemini returns 400 with "API key not valid" or "Please pass a valid API key".
                is_auth_error = resp.status_code in (401, 403) or (
                    resp.status_code == 400
                    and any(kw in resp_lower for kw in _AUTH_ERROR_KEYWORDS)
                )

                if resp.status_code == 200:
                    models = []
                    try:
                        data = resp.json()
                        models = [m["id"] for m in data.get("data", []) if "id" in m]
                    except (ValueError, KeyError, TypeError):
                        pass
                    if not models and test_model:
                        return await self._probe_chat_fallback(client, test_model, headers, provider_id, t0)
                    return TestResult(
                        success=True,
                        message=f"Connected successfully to {self.base_url}",
                        latency_ms=latency_ms,
                        models=models if models else None,
                    )
                if is_auth_error:
                    diag, diag_guide = self._diagnose_failure(
                        provider_id,
                        resp.status_code,
                        resp_text,
                        api_key_configured=self.api_key_configured,
                    )
                    return _failed_test_result(
                        diag,
                        diag_guide,
                        message=f"Authentication failed ({resp.status_code}): {diag_guide or 'Invalid credentials'}",
                        latency_ms=latency_ms,
                        fallback_error="Authentication failed",
                        fallback_status=resp.status_code,
                    )
                return await self._probe_chat_fallback(client, test_model, headers, provider_id, t0)
            except Exception as exc:
                latency_ms = round((time.perf_counter() - t0) * 1000, 2)
                diag, diag_guide = self._diagnose_failure(
                    provider_id,
                    getattr(exc, "status_code", None),
                    exc,
                    api_key_configured=self.api_key_configured,
                )
                return _failed_test_result(
                    diag,
                    diag_guide,
                    message=f"Connection error: {type(exc).__name__} - {sanitize_error_detail(exc)}",
                    latency_ms=latency_ms,
                    fallback_error=type(exc).__name__,
                )

    async def list_models(self) -> list[str]:
        """
        Fetches the available model list from the provider API.
        """
        self._validate_credentials()

        if self.mock_server:
            resp = await self.mock_server.handle_models_list()
            if resp.status_code != 200:
                raise RuntimeError(f"Failed to list models: status {resp.status_code}")
            data = resp.json()
            return [m["id"] for m in data.get("data", []) if "id" in m]

        url = f"{self._endpoint_base_url()}/models"
        await assert_safe_llm_url(url, allow_private=self._allow_private)
        headers = self._get_headers()

        async with create_async_client(timeout=10.0, trust_env=not is_local_or_lan_url(url)) as client:
            try:
                resp = await client.get(url, headers=headers)
                if resp.status_code in (401, 403):
                    raise ValueError(f"Authentication error listing models: {resp.text}")
                if resp.status_code == 200:
                    data = resp.json()
                    models = [m["id"] for m in data.get("data", []) if "id" in m]
                    if models:
                        return models
            except (httpx.RequestError, ValueError) as exc:
                if isinstance(exc, ValueError):
                    raise

        # Provider does not support the model listing endpoint
        return []


_OPENAI_REASONING_PREFIXES = ("gpt-5", "gpt-6", "o1", "o3", "o4")
_OPENAI_NO_NONE_EFFORT_PREFIXES = ("gpt-6.1-sol", "gpt-6-astra")
_OPENAI_REASONING_REJECTED_PARAMS = ("temperature", "top_p", "logprobs", "top_logprobs")


class OpenAILLMAdapter(OpenAICompatibleLLMAdapter):
    """Official OpenAI API Adapter (GPT-6 Luna, GPT-6.1 Sol)."""

    _MAX_TOKENS_KEY = "max_completion_tokens"

    def _reasoning_fields(self, effort: str | None, model: str) -> dict[str, Any]:
        if effort == "none" and model.strip().lower().startswith(_OPENAI_NO_NONE_EFFORT_PREFIXES):
            return {"reasoning_effort": "low"}
        return super()._reasoning_fields(effort, model)

    def _build_payload(
        self, messages: list[ChatMessage], model: str, temperature: float = 1.0,
        stream: bool = False, extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = super()._build_payload(messages, model, temperature=temperature, stream=stream, extra=extra)
        if model.strip().lower().startswith(_OPENAI_REASONING_PREFIXES) and payload.get("reasoning_effort") != "none":
            for key in _OPENAI_REASONING_REJECTED_PARAMS:
                payload.pop(key, None)
        if "max_tokens" in payload:
            payload["max_completion_tokens"] = payload.pop("max_tokens")
        return payload
