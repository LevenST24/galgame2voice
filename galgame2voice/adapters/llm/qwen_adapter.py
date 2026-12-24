"""
Qwen / DashScope LLM Adapter for galgame2voice.
Connects to Alibaba Cloud DashScope OpenAI-compatible endpoint.
"""

from typing import Any
from galgame2voice.adapters.base import ChatMessage
from galgame2voice.adapters.llm.openai_adapter import OpenAICompatibleLLMAdapter


class QwenLLMAdapter(OpenAICompatibleLLMAdapter):
    """Qwen / DashScope OpenAI-compatible API Adapter."""

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1",
        client_override: Any | None = None,
        **kwargs: Any,
    ):
        super().__init__(
            api_key=api_key,
            base_url=base_url,
            client_override=client_override,
            **kwargs,
        )

    @property
    def _usage_on_request(self) -> bool:
        return True

    def _build_payload(
        self, messages: list[ChatMessage], model: str, temperature: float = 1.0,
        stream: bool = False, extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # DashScope takes temperature in [0, 2) and top_p above 0, while the session sliders
        # reach 2.0 and 0: keep their ends just inside, or every reply fails.
        payload = super()._build_payload(messages, model, temperature=temperature, stream=stream, extra=extra)
        if isinstance(payload.get("temperature"), (int, float)) and payload["temperature"] >= 2:
            payload["temperature"] = 1.99
        if isinstance(payload.get("top_p"), (int, float)) and payload["top_p"] <= 0:
            payload["top_p"] = 0.01
        return payload
