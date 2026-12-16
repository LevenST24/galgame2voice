"""Unit tests for adapter registry and provider routing."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

from galgame2voice.adapters.llm.deepseek_adapter import DeepSeekLLMAdapter
from galgame2voice.adapters.llm.openai_adapter import OpenAICompatibleLLMAdapter
from galgame2voice.adapters.registry import (
    ADAPTER_CLASS_MAP,
    PROVIDER_PRESETS,
    get_llm_adapter,
    get_provider_preset,
    list_builtin_provider_presets,
    list_provider_presets,
)


def test_adapter_class_map_matches_provider_presets():
    assert set(ADAPTER_CLASS_MAP.keys()) == set(PROVIDER_PRESETS.keys())
    for pid, preset in PROVIDER_PRESETS.items():
        cls, default_url = ADAPTER_CLASS_MAP[pid]
        assert cls is preset["adapter_class"]
        assert default_url == preset["default_base_url"]


def test_list_and_get_provider_presets():
    presets = list_provider_presets()
    assert len(presets) == len(PROVIDER_PRESETS)

    builtin = list_builtin_provider_presets()
    by_id = {p["id"]: p for p in builtin}
    assert by_id["custom"]["requires_api_key"] is False
    assert by_id["deepseek"]["requires_api_key"] is True

    assert get_provider_preset("DeepSeek")["id"] == "deepseek"
    assert get_provider_preset("nonexistent-provider") is None


def test_get_llm_adapter_resolves_string_dict_and_object_configs():
    dummy_client = MagicMock()

    adapter_from_str = get_llm_adapter("DeepSeek", api_key="sk-ds", client_override=dummy_client)
    assert isinstance(adapter_from_str, DeepSeekLLMAdapter)
    assert adapter_from_str.base_url == "https://api.deepseek.com"

    adapter_from_dict = get_llm_adapter(
        {
            "provider_type": "deepseek",
            "api_key": "sk-dict",
            "api_base_url": "https://custom.ds.example/v1",
            "custom_headers": {"X-Test": "1"},
            "reasoning_effort": "low",
        },
        client_override=dummy_client,
    )
    assert isinstance(adapter_from_dict, DeepSeekLLMAdapter)
    assert adapter_from_dict.base_url == "https://custom.ds.example/v1"
    assert adapter_from_dict.api_key == "sk-dict"

    cfg_obj = SimpleNamespace(
        id="deepseek",
        api_key="sk-obj",
        base_url="https://obj.ds.example/v1",
    )
    adapter_from_obj = get_llm_adapter(cfg_obj, client_override=dummy_client)
    assert isinstance(adapter_from_obj, DeepSeekLLMAdapter)
    assert adapter_from_obj.base_url == "https://obj.ds.example/v1"


def test_get_llm_adapter_unknown_provider_falls_back_to_openai_compatible():
    dummy_client = MagicMock()
    adapter = get_llm_adapter("unknown-provider", api_key="sk-unk", client_override=dummy_client)
    assert type(adapter) is OpenAICompatibleLLMAdapter
    assert adapter.base_url == "https://api.openai.com/v1"

    custom_adapter = get_llm_adapter(
        "unknown-provider",
        api_key="sk-unk",
        base_url="https://custom-unknown.example/v1",
        client_override=dummy_client,
    )
    assert type(custom_adapter) is OpenAICompatibleLLMAdapter
    assert custom_adapter.base_url == "https://custom-unknown.example/v1"
