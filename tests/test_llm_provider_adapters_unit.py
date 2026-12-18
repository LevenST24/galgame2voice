"""Unit tests for the 8 OpenAI-compatible LLM provider adapter subclasses."""

from __future__ import annotations

import json
from typing import Any

import httpx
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


def _make_mock_client(
    *,
    json_body: dict[str, Any] | None = None,
    sse_lines: list[str] | None = None,
    captured: list[dict[str, Any]] | None = None,
) -> httpx.AsyncClient:
    """Create an httpx.AsyncClient backed by MockTransport without network I/O."""

    async def handler(request: httpx.Request) -> httpx.Response:
        if captured is not None:
            captured.append(
                {
                    "method": request.method,
                    "url": str(request.url),
                    "headers": dict(request.headers),
                    "body": json.loads(request.content.decode("utf-8")) if request.content else None,
                }
            )
        if sse_lines is not None:
            payload = "\n".join(sse_lines) + "\n"
            return httpx.Response(
                200,
                content=payload.encode("utf-8"),
                headers={"content-type": "text/event-stream"},
            )
        return httpx.Response(200, json=json_body or {"choices": [{"message": {"content": "ok"}}]})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ---------------------------------------------------------------------------
# Defaults, URL normalization, headers, and model defaults
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("adapter_cls", "init_kwargs", "expected_base_url", "expected_auth_header"),
    [
        (CustomLLMAdapter, {}, "http://127.0.0.1:11434/v1", "Bearer custom"),
        (CustomLLMAdapter, {"api_key": "  sk-local  "}, "http://127.0.0.1:11434/v1", "Bearer sk-local"),
        (DeepSeekLLMAdapter, {"api_key": "sk-ds"}, "https://api.deepseek.com/v1", "Bearer sk-ds"),
        (
            GeminiLLMAdapter,
            {"api_key": "sk-gem"},
            "https://generativelanguage.googleapis.com/v1beta/openai",
            "Bearer sk-gem",
        ),
        (GLMLLMAdapter, {"api_key": "sk-glm"}, "https://open.bigmodel.cn/api/paas/v4", "Bearer sk-glm"),
        (MoonshotLLMAdapter, {"api_key": "sk-moon"}, "https://api.moonshot.cn/v1", "Bearer sk-moon"),
        (
            QwenLLMAdapter,
            {"api_key": "sk-qwen"},
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
            "Bearer sk-qwen",
        ),
        (SiliconFlowLLMAdapter, {"api_key": "sk-sf"}, "https://api.siliconflow.cn/v1", "Bearer sk-sf"),
        (XAILLMAdapter, {"api_key": "sk-xai"}, "https://api.x.ai/v1", "Bearer sk-xai"),
    ],
)
def test_provider_defaults_and_headers(
    adapter_cls: type,
    init_kwargs: dict[str, Any],
    expected_base_url: str,
    expected_auth_header: str,
) -> None:
    adapter = adapter_cls(**init_kwargs)
    assert adapter.base_url == expected_base_url
    headers = adapter._get_headers()
    assert headers["Authorization"] == expected_auth_header
    assert headers["Content-Type"] == "application/json"


@pytest.mark.parametrize(
    ("adapter_cls", "raw_url", "expected_url"),
    [
        (CustomLLMAdapter, "http://127.0.0.1:11434/v1/", "http://127.0.0.1:11434/v1"),
        (DeepSeekLLMAdapter, "https://api.deepseek.com/v1/chat/completions", "https://api.deepseek.com/v1"),
        (
            GeminiLLMAdapter,
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions/",
            "https://generativelanguage.googleapis.com/v1beta/openai",
        ),
        (GLMLLMAdapter, "https://open.bigmodel.cn/api/paas/v4/", "https://open.bigmodel.cn/api/paas/v4"),
        (MoonshotLLMAdapter, "https://api.moonshot.cn/v1/chat/completions", "https://api.moonshot.cn/v1"),
        (
            QwenLLMAdapter,
            "https://dashscope.aliyuncs.com/compatible-mode/v1/",
            "https://dashscope.aliyuncs.com/compatible-mode/v1",
        ),
        (SiliconFlowLLMAdapter, "https://api.siliconflow.cn/v1/chat/completions", "https://api.siliconflow.cn/v1"),
        (XAILLMAdapter, "https://api.x.ai/v1/", "https://api.x.ai/v1"),
    ],
)
def test_provider_url_normalization(adapter_cls: type, raw_url: str, expected_url: str) -> None:
    kwargs: dict[str, Any] = {"base_url": raw_url}
    if adapter_cls is not CustomLLMAdapter:
        kwargs["api_key"] = "sk-test"
    adapter = adapter_cls(**kwargs)
    assert adapter._endpoint_base_url() == expected_url


def test_custom_adapter_api_key_configured_flag() -> None:
    assert CustomLLMAdapter().api_key_configured is False
    assert CustomLLMAdapter(api_key="   ").api_key_configured is False
    assert CustomLLMAdapter(api_key="sk-local").api_key_configured is True


def test_xai_default_model_and_provider_id() -> None:
    adapter = XAILLMAdapter(api_key="sk-xai")
    assert adapter.default_model == "grok-4.7"
    assert adapter.provider_id == "xai"
    custom_default = XAILLMAdapter(api_key="sk-xai", default_model="grok-4.20-0309-non-reasoning")
    assert custom_default.default_model == "grok-4.20-0309-non-reasoning"


def test_gemini_is_gemini_flag() -> None:
    assert GeminiLLMAdapter(api_key="sk-gem")._is_gemini is True
    assert DeepSeekLLMAdapter(api_key="sk-ds")._is_gemini is False


# ---------------------------------------------------------------------------
# Subclass-specific reasoning fields and payload normalization
# ---------------------------------------------------------------------------


def test_deepseek_reasoning_fields() -> None:
    adapter = DeepSeekLLMAdapter(api_key="sk-ds")
    assert adapter._reasoning_fields("none", "deepseek-v4-pro") == {"thinking": {"type": "disabled"}}
    assert adapter._reasoning_fields("low", "deepseek-v4-pro") == {"reasoning_effort": "low"}


def test_gemini_reasoning_fields() -> None:
    adapter = GeminiLLMAdapter(api_key="sk-gem")
    assert adapter._reasoning_fields("none", "gemini-3.8-flash") == {"reasoning_effort": "minimal"}
    assert adapter._reasoning_fields("high", "gemini-3.8-flash") == {"reasoning_effort": "high"}


def test_glm_reasoning_fields_and_temperature_cap() -> None:
    adapter = GLMLLMAdapter(api_key="sk-glm")
    assert adapter._reasoning_fields(None, "glm-5.3") == {}
    assert adapter._reasoning_fields("none", "glm-5.3") == {"reasoning_effort": "low"}
    assert adapter._reasoning_fields("medium", "glm-5.3-flash") == {"reasoning_effort": "high"}
    assert adapter._reasoning_fields("low", "glm-5.2") == {"reasoning_effort": "low"}
    assert adapter._reasoning_fields("none", "glm-4.7-flash") == {"thinking": {"type": "disabled"}}
    assert adapter._reasoning_fields("high", "glm-4.7-flash") == {}

    payload = adapter._build_payload(
        [ChatMessage(role="user", content="hi")],
        model="glm-5.3",
        temperature=1.8,
    )
    assert payload["temperature"] == 1.0


def test_moonshot_kimi_k3_reasoning_and_payload_rules() -> None:
    adapter = MoonshotLLMAdapter(api_key="sk-moon")
    assert adapter._reasoning_fields("none", "kimi-k3.1-pro") == {"reasoning_effort": "low"}
    assert adapter._reasoning_fields("medium", "kimi-k3") == {"reasoning_effort": "high"}

    payload = adapter._build_payload(
        [ChatMessage(role="user", content="hi")],
        model="kimi-k3.1-pro",
        temperature=0.7,
        extra={"top_p": 0.9, "presence_penalty": 0.1, "frequency_penalty": 0.2, "max_tokens": 512},
    )
    for forbidden in ("temperature", "top_p", "presence_penalty", "frequency_penalty", "max_tokens"):
        assert forbidden not in payload
    assert payload["max_completion_tokens"] == 512


def test_qwen_payload_clamps_temperature_and_top_p() -> None:
    adapter = QwenLLMAdapter(api_key="sk-qwen")
    payload = adapter._build_payload(
        [ChatMessage(role="user", content="hi")],
        model="qwen-plus",
        temperature=2.0,
        extra={"top_p": 0},
    )
    assert payload["temperature"] == 1.99
    assert payload["top_p"] == 0.01


def test_xai_reasoning_and_payload_rules() -> None:
    adapter = XAILLMAdapter(api_key="sk-xai")
    assert adapter._reasoning_fields("none", "grok-4.7") == {"reasoning_effort": "low"}
    assert adapter._reasoning_fields("none", "grok-4.20-0309-non-reasoning") == {}

    reasoning_payload = adapter._build_payload(
        [ChatMessage(role="user", content="hi")],
        model="grok-4.7",
        extra={"frequency_penalty": 0.5, "presence_penalty": 0.5, "stop": ["END"]},
    )
    for forbidden in ("frequency_penalty", "presence_penalty", "stop"):
        assert forbidden not in reasoning_payload

    non_reasoning_payload = adapter._build_payload(
        [ChatMessage(role="user", content="hi")],
        model="grok-4.20-0309-non-reasoning",
        extra={"frequency_penalty": 0.5, "presence_penalty": 0.5, "stop": ["END"]},
    )
    assert non_reasoning_payload["frequency_penalty"] == 0.5
    assert non_reasoning_payload["presence_penalty"] == 0.5
    assert non_reasoning_payload["stop"] == ["END"]


# ---------------------------------------------------------------------------
# Chat and streaming formatting across all 8 subclasses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("adapter_cls", "init_kwargs", "model_name"),
    [
        (CustomLLMAdapter, {}, "llama3.2"),
        (DeepSeekLLMAdapter, {"api_key": "sk-ds"}, "deepseek-flash"),
        (GeminiLLMAdapter, {"api_key": "sk-gem"}, "gemini-3.8-flash"),
        (GLMLLMAdapter, {"api_key": "sk-glm"}, "glm-4.7-flash"),
        (MoonshotLLMAdapter, {"api_key": "sk-moon"}, "kimi-k3"),
        (QwenLLMAdapter, {"api_key": "sk-qwen"}, "qwen-plus"),
        (SiliconFlowLLMAdapter, {"api_key": "sk-sf"}, "deepseek-ai/DeepSeek-V3"),
        (XAILLMAdapter, {"api_key": "sk-xai"}, "grok-4.7"),
    ],
)
async def test_all_subclasses_stream_chat_formatting(
    adapter_cls: type,
    init_kwargs: dict[str, Any],
    model_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_stream: list[dict[str, Any]] = []
    stream_client = _make_mock_client(
        sse_lines=[
            'data: {"choices": [{"delta": {"content": "hel"}}]}',
            'data: {"choices": [{"delta": {"content": "lo"}}]}',
            "data: [DONE]",
        ],
        captured=captured_stream,
    )
    monkeypatch.setattr(
        "galgame2voice.adapters.llm.openai_adapter.get_llm_http_client",
        lambda *_args, **_kwargs: stream_client,
    )
    async def _noop_safe_url(*_args: Any, **_kwargs: Any) -> None:
        return None

    monkeypatch.setattr(
        "galgame2voice.adapters.base.assert_safe_llm_url",
        _noop_safe_url,
    )
    try:
        adapter = adapter_cls(**init_kwargs)
        chunks = [
            chunk
            async for chunk in adapter.stream_chat(
                [ChatMessage(role="user", content="ping")],
                model=model_name,
            )
        ]
        assert "".join(chunks) == "hello"
        assert len(captured_stream) == 1
        assert captured_stream[0]["url"].endswith("/chat/completions")
        assert captured_stream[0]["body"]["model"] == model_name
        assert captured_stream[0]["body"]["stream"] is True
    finally:
        await stream_client.aclose()
