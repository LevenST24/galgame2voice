"""
OpenAI-compatible LLM Adapter implementation for galgame2voice.
Supports standard OpenAI REST endpoints, streaming SSE parsing, connection testing, and model discovery.
"""

import contextlib
import asyncio
import logging
from typing import AsyncIterator, Any
import httpx

from galgame2voice.adapters.base import (
    BaseLLMAdapter,
    ChatMessage,
    TestResult,
    TRANSIENT_STATUS_CODES,
    assert_safe_llm_url,
    calculate_backoff_delay,
    get_llm_http_client,
    iter_text_lines,
    parse_retry_after,
    parse_sse_lines,
    stream_llm_with_retry,
    stream_request_timeout,
    validate_stream_completion,
)
from galgame2voice.adapters.llm.openai_helpers import (
    _AUTH_ERROR_KEYWORDS,
    _CHAT_COMPLETIONS_SUFFIX,
    _GEMINI_UNSUPPORTED_PARAMS,
    _OPENAI_NO_NONE_EFFORT_PREFIXES,
    _OPENAI_REASONING_PREFIXES,
    _OPENAI_REASONING_REJECTED_PARAMS,
    _OPENAI_STREAM_RETRY_POLICY,
    _ZERO_DEFAULT_PENALTIES,
    _failed_test_result,
    _has_choices,
    _strip_chat_completions_suffix,
    build_openai_headers,
    build_openai_payload,
    diagnose_openai_failure,
    extract_finish_reason,
    filter_openai_payload_kwargs,
    parse_non_stream_json_reply,
    probe_chat_fallback,
    resolve_openai_test_model,
    run_openai_test_connection,
)
from galgame2voice.utils.http_client import create_async_client, get_shared_async_client, is_local_or_lan_url

logger = logging.getLogger("galgame2voice.adapters.llm.openai")

__all__ = [
    "OpenAICompatibleLLMAdapter",
    "OpenAILLMAdapter",
    "_AUTH_ERROR_KEYWORDS",
    "_CHAT_COMPLETIONS_SUFFIX",
    "_GEMINI_UNSUPPORTED_PARAMS",
    "_OPENAI_NO_NONE_EFFORT_PREFIXES",
    "_OPENAI_REASONING_PREFIXES",
    "_OPENAI_REASONING_REJECTED_PARAMS",
    "_OPENAI_STREAM_RETRY_POLICY",
    "_ZERO_DEFAULT_PENALTIES",
    "_failed_test_result",
    "_has_choices",
    "_strip_chat_completions_suffix",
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
        reason = extract_finish_reason(chunk)
        if reason:
            self.last_finish_reason = reason
        return reason

    def _resolve_test_model(self, model: str | None = None) -> str:
        return resolve_openai_test_model(
            model,
            default_model=str(getattr(self, "default_model", "") or "").strip(),
            extra_config=self.extra_config,
            provider_id_attr=getattr(self, "provider_id", None),
            base_url=self.base_url,
        )

    def _get_headers(self) -> dict[str, str]:
        return build_openai_headers(self.api_key, self.extra_config)

    @property
    def _is_gemini(self) -> bool:
        """Returns True if base_url points to Google Gemini's OpenAI-compat endpoint."""
        return "googleapis.com" in (self.base_url or "")

    def _filter_payload_kwargs(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        return filter_openai_payload_kwargs(kwargs, is_gemini=self._is_gemini)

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
        return build_openai_payload(
            messages,
            model,
            temperature=temperature,
            stream=stream,
            extra=extra,
            default_reasoning_effort=self.reasoning_effort,
            reasoning_fields_fn=self._reasoning_fields,
            is_gemini=self._is_gemini,
        )

    def _parse_non_stream_json_reply(self, data: Any, body: str, status_code: int) -> tuple[str | None, str | None]:
        return parse_non_stream_json_reply(data, body, status_code, on_finish_reason=self._record_finish_reason)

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

    async def stream_chat(
        self,
        messages: list[ChatMessage],
        model: str,
        temperature: float = 1.0,
        **kwargs: Any,
    ) -> AsyncIterator[str]:
        """Asynchronously streams text tokens via Server-Sent Events (SSE) with retries."""
        self.last_finish_reason = None
        client_override = kwargs.get("client_override")
        if client_override is not None:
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
        return diagnose_openai_failure(
            provider_id, status_code, raw_error, api_key_configured=api_key_configured, log=logger
        )

    _MAX_TOKENS_KEY = "max_tokens"

    async def _probe_chat_fallback(
        self,
        client: httpx.AsyncClient,
        test_model: str,
        headers: dict[str, str],
        provider_id: str | None,
        t0: float,
    ) -> TestResult:
        return await probe_chat_fallback(
            client,
            chat_url=f"{self._endpoint_base_url()}/chat/completions",
            base_url=self.base_url,
            test_model=test_model,
            headers=headers,
            provider_id=provider_id,
            t0=t0,
            max_tokens_key=self._MAX_TOKENS_KEY,
            reasoning_fields=self._reasoning_fields(self.reasoning_effort, test_model),
            api_key_configured=self.api_key_configured,
            log=logger,
        )

    async def test_connection(self, model: str | None = None) -> TestResult:
        """Tests connectivity and validates API credentials against the provider."""
        provider_id = (
            self.extra_config.get("provider_id")
            or self.extra_config.get("provider_type")
            or getattr(self, "provider_id", None)
        )
        if not self.api_key:
            diag, diag_guide = self._diagnose_failure(
                provider_id, None, "Authentication failed: API key is not configured", api_key_configured=False
            )
            return _failed_test_result(
                diag, diag_guide, message="Authentication failed: Invalid API key", latency_ms=None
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

        test_model = self._resolve_test_model(model)
        return await run_openai_test_connection(
            endpoint_base_url=self._endpoint_base_url(),
            base_url=self.base_url,
            test_model=test_model,
            headers=self._get_headers(),
            provider_id=provider_id,
            allow_private=self._allow_private,
            max_tokens_key=self._MAX_TOKENS_KEY,
            reasoning_fields=self._reasoning_fields(self.reasoning_effort, test_model),
            api_key_configured=self.api_key_configured,
            client_factory=create_async_client,
            log=logger,
        )

    async def list_models(self) -> list[str]:
        """Fetches the available model list from the provider API."""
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

        return []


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
