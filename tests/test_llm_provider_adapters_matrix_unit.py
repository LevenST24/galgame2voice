"""Unit tests for all 8 LLM provider adapters (matrix)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from galgame2voice.adapters.base import ChatMessage
from galgame2voice.adapters.llm.custom_adapter import CustomLLMAdapter
from galgame2voice.adapters.llm.deepseek_adapter import DeepSeekLLMAdapter
from galgame2voice.adapters.llm.gemini_adapter import GeminiLLMAdapter
from galgame2voice.adapters.llm.glm_adapter import GLMLLMAdapter
from galgame2voice.adapters.llm.moonshot_adapter import MoonshotLLMAdapter
from galgame2voice.adapters.llm.qwen_adapter import QwenLLMAdapter
from galgame2voice.adapters.llm.siliconflow_adapter import SiliconFlowLLMAdapter
from galgame2voice.adapters.llm.xai_adapter import XAILLMAdapter


@pytest.mark.parametrize(
    ("adapter_cls", "expected_default_url"),
    [
        (CustomLLMAdapter, "http://127.0.0.1:11434/v1"),
        (DeepSeekLLMAdapter, "https://api.deepseek.com/v1"),
        (GeminiLLMAdapter, "https://generativelanguage.googleapis.com/v1beta/openai"),
        (GLMLLMAdapter, "https://open.bigmodel.cn/api/paas/v4"),
        (MoonshotLLMAdapter, "https://api.moonshot.cn/v1"),
        (QwenLLMAdapter, "https://dashscope.aliyuncs.com/compatible-mode/v1"),
        (SiliconFlowLLMAdapter, "https://api.siliconflow.cn/v1"),
        (XAILLMAdapter, "https://api.x.ai/v1"),
    ],
)
def test_adapter_default_base_url_and_override(adapter_cls, expected_default_url: str):
    dummy_client = MagicMock()
    adapter = adapter_cls(api_key="test-key", client_override=dummy_client)
    assert adapter.base_url == expected_default_url

    custom_url = "https://proxy.example.com/v1"
    overridden = adapter_cls(api_key="test-key", base_url=custom_url, client_override=dummy_client)
    assert overridden.base_url == custom_url


def test_custom_adapter_api_key_configured():
    dummy_client = MagicMock()
    unconfigured = CustomLLMAdapter(api_key="   ", client_override=dummy_client)
    assert unconfigured.api_key_configured is False
    assert unconfigured.api_key == "custom"

    configured = CustomLLMAdapter(api_key="sk-local-123", client_override=dummy_client)
    assert configured.api_key_configured is True
    assert configured.api_key == "sk-local-123"


def test_deepseek_adapter_reasoning_fields():
    adapter = DeepSeekLLMAdapter(api_key="k", client_override=MagicMock())
    assert adapter._reasoning_fields("none", "deepseek-flash") == {"thinking": {"type": "disabled"}}
    assert adapter._reasoning_fields("high", "deepseek-flash") == {"reasoning_effort": "high"}


def test_gemini_adapter_is_gemini_and_reasoning_fields():
    adapter = GeminiLLMAdapter(api_key="k", client_override=MagicMock())
    assert adapter._is_gemini is True
    assert adapter._reasoning_fields("none", "gemini-3.8-flash") == {"reasoning_effort": "minimal"}
    assert adapter._reasoning_fields("low", "gemini-3.8-flash") == {"reasoning_effort": "low"}


def test_glm_adapter_reasoning_fields_and_temperature_clamp():
    adapter = GLMLLMAdapter(api_key="k", client_override=MagicMock())
    assert adapter._reasoning_fields(None, "glm-5.3") == {}
    assert adapter._reasoning_fields("none", "glm-5.3-flash") == {"reasoning_effort": "low"}
    assert adapter._reasoning_fields("medium", "glm-5.3") == {"reasoning_effort": "high"}
    assert adapter._reasoning_fields("low", "glm-5.2") == {"reasoning_effort": "low"}
    assert adapter._reasoning_fields("none", "glm-4.7-flash") == {"thinking": {"type": "disabled"}}
    assert adapter._reasoning_fields("high", "glm-4.7-flash") == {}

    msgs = [ChatMessage(role="user", content="hi")]
    payload = adapter._build_payload(msgs, model="glm-4.7-flash", temperature=1.5)
    assert payload["temperature"] == 1.0


def test_moonshot_adapter_kimi_k3_reasoning_and_payload():
    adapter = MoonshotLLMAdapter(api_key="k", client_override=MagicMock())
    assert adapter._reasoning_fields("none", "kimi-k3.1-pro") == {"reasoning_effort": "low"}
    assert adapter._reasoning_fields("medium", "kimi-k3.1-pro") == {"reasoning_effort": "high"}

    msgs = [ChatMessage(role="user", content="hi")]
    payload = adapter._build_payload(
        msgs,
        model="kimi-k3.1-pro",
        temperature=0.7,
        extra={"top_p": 0.9, "presence_penalty": 0.1, "frequency_penalty": 0.2, "max_tokens": 512},
    )
    for forbidden in ("temperature", "top_p", "presence_penalty", "frequency_penalty", "max_tokens"):
        assert forbidden not in payload
    assert payload["max_completion_tokens"] == 512


def test_qwen_adapter_clamps_temperature_and_top_p():
    adapter = QwenLLMAdapter(api_key="k", client_override=MagicMock())
    msgs = [ChatMessage(role="user", content="hi")]
    payload = adapter._build_payload(
        msgs,
        model="qwen-plus",
        temperature=2.0,
        extra={"top_p": 0.0},
    )
    assert payload["temperature"] == 1.99
    assert payload["top_p"] == 0.01


def test_xai_adapter_reasoning_and_payload():
    adapter = XAILLMAdapter(api_key="k", client_override=MagicMock())
    assert adapter.default_model == "grok-4.7"
    assert adapter.provider_id == "xai"
    assert adapter._reasoning_fields("none", "grok-4.7") == {"reasoning_effort": "low"}
    assert adapter._reasoning_fields("high", "grok-4.20-0309-non-reasoning") == {}

    msgs = [ChatMessage(role="user", content="hi")]
    reasoning_payload = adapter._build_payload(
        msgs,
        model="grok-4.7",
        extra={"frequency_penalty": 0.1, "presence_penalty": 0.2, "stop": ["END"]},
    )
    for key in ("frequency_penalty", "presence_penalty", "stop"):
        assert key not in reasoning_payload

    non_reasoning_payload = adapter._build_payload(
        msgs,
        model="grok-4.20-0309-non-reasoning",
        extra={"frequency_penalty": 0.1, "presence_penalty": 0.2, "stop": ["END"]},
    )
    assert non_reasoning_payload["frequency_penalty"] == 0.1
    assert non_reasoning_payload["presence_penalty"] == 0.2
    assert non_reasoning_payload["stop"] == ["END"]
