"""
Custom OpenAI-compatible LLM Adapter for galgame2voice.
Connects to local/self-hosted endpoints (Ollama, vLLM, LM Studio, LocalAI, etc.).
"""

import contextlib
from typing import Any, AsyncIterator, Callable
from galgame2voice.adapters.base import ChatMessage, clean_api_key
from galgame2voice.adapters.llm.ollama_native import (
    build_ollama_payload,
    describe_ollama_model,
    give_up_long_context,
    ollama_consumer,
    ollama_root,
)
from galgame2voice.adapters.llm.openai_adapter import OpenAICompatibleLLMAdapter


class CustomLLMAdapter(OpenAICompatibleLLMAdapter):
    """Custom / Local OpenAI-compatible API Adapter."""

    # stream_chat takes a ``reply_schema`` and has the server hold the reply to it where it can.
    accepts_reply_schema = True

    def __init__(
        self,
        api_key: str = "",
        base_url: str = "http://127.0.0.1:11434/v1",
        client_override: Any | None = None,
        **kwargs: Any,
    ):
        cleaned_key = clean_api_key(api_key)
        self._api_key_configured = bool(cleaned_key)
        # Allow default or user api_key for local proxies
        super().__init__(
            api_key=cleaned_key or "custom",
            base_url=base_url,
            client_override=client_override,
            **kwargs,
        )

    @property
    def api_key_configured(self) -> bool:
        return self._api_key_configured

    async def _route_stream_request(
        self, url: str, payload: dict[str, Any], headers: dict[str, str],
    ) -> tuple[str, dict[str, Any], Callable[[AsyncIterator[str]], AsyncIterator[str]]]:
        """Talks to a local Ollama through its own API, which can set the context length."""
        root = ollama_root(self._endpoint_base_url())
        reply_schema = payload.pop("reply_schema", None)
        if root is not None:
            info = await describe_ollama_model(
                root, payload["model"], client=self._http_client_for(root), headers=self._get_headers(),
                allow_private=self._allow_private,
            )
            if info is not None:
                body = build_ollama_payload(root, payload, info, reply_schema)
                return f"{root}/api/chat", body, ollama_consumer(self._consume_sse_stream)
        return await super()._route_stream_request(url, payload, headers)

    async def stream_chat(
        self, messages: list[ChatMessage], model: str, temperature: float = 1.0, **kwargs: Any,
    ) -> AsyncIterator[str]:
        """Streams a reply; an Ollama without memory for the longer context is asked again without it."""
        root = ollama_root(self._endpoint_base_url())
        while True:
            yielded_any = False
            tokens = super().stream_chat(messages, model, temperature, **kwargs)
            try:
                async with contextlib.aclosing(tokens):
                    async for token in tokens:
                        yielded_any = True
                        yield token
                return
            except RuntimeError as exc:
                if yielded_any or root is None or not give_up_long_context(root, model, exc):
                    raise
