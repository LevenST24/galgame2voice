"""
Provider Registry and Adapter Factory for galgame2voice.
Maintains default configurations and model presets for 10+ major LLM providers.
"""

from typing import Any

from galgame2voice.adapters.base import BaseLLMAdapter
from galgame2voice.adapters.llm import (
    OpenAICompatibleLLMAdapter,
    OpenAILLMAdapter,
    DeepSeekLLMAdapter,
    QwenLLMAdapter,
    GLMLLMAdapter,
    MoonshotLLMAdapter,
    SiliconFlowLLMAdapter,
    XAILLMAdapter,
    GeminiLLMAdapter,
    AnthropicAdapter,
    CustomLLMAdapter,
)
from galgame2voice.utils.provider_diagnostics import (
    BUILTIN_PROVIDER_METADATA,
    resolve_preset_default_model_by_url as resolve_preset_default_model_by_url,
)


_ADAPTER_CLASSES: dict[str, type[BaseLLMAdapter]] = {
    "gemini": GeminiLLMAdapter,
    "openai": OpenAILLMAdapter,
    "deepseek": DeepSeekLLMAdapter,
    "anthropic": AnthropicAdapter,
    "xai": XAILLMAdapter,
    "glm": GLMLLMAdapter,
    "qwen": QwenLLMAdapter,
    "custom": CustomLLMAdapter,
    "siliconflow": SiliconFlowLLMAdapter,
    "moonshot": MoonshotLLMAdapter,
}

PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    pid: {
        **meta,
        "preset_models": list(meta["preset_models"]),
        "adapter_class": _ADAPTER_CLASSES[pid],
    }
    for pid, meta in BUILTIN_PROVIDER_METADATA.items()
}

RETIRED_CHAT_MODELS: dict[tuple[str, str], tuple[str, str | None]] = {
    ("anthropic", "claude-sonnet-4-20250514"): ("claude-sonnet-5-5", "none"),
    ("anthropic", "claude-3-7-sonnet-20250224"): ("claude-sonnet-5-5", "none"),
    ("anthropic", "claude-3-5-sonnet-20241022"): ("claude-sonnet-5-5", "none"),
    ("anthropic", "claude-haiku-4-20250414"): ("claude-haiku-5-5", "none"),
    ("anthropic", "claude-3-5-haiku-20241022"): ("claude-haiku-5-5", "none"),
    ("anthropic", "claude-opus-4-20250514"): ("claude-opus-5-5", "none"),
    ("deepseek", "deepseek-chat"): ("deepseek-flash", "none"),
    ("deepseek", "deepseek-reasoner"): ("deepseek-flash", None),
    ("openai", "gpt-4o"): ("gpt-6-luna", "none"),
    ("openai", "gpt-4o-mini"): ("gpt-6-luna", "none"),
    ("openai", "gpt-4-turbo"): ("gpt-6-luna", "none"),
    ("openai", "gpt-3.5-turbo"): ("gpt-6-luna", "none"),
    ("openai", "o3-mini"): ("gpt-6.1-sol", None),
    ("gemini", "gemini-2.5-flash"): ("gemini-3.8-flash", None),
    ("gemini", "gemini-2.5-pro"): ("gemini-3.8-flash", None),
    ("gemini", "gemini-2.0-flash"): ("gemini-3.8-flash", None),
    ("gemini", "gemini-1.5-flash"): ("gemini-3.8-flash", None),
    ("gemini", "gemini-1.5-pro"): ("gemini-3.8-flash", None),
    ("xai", "grok-3"): ("grok-4.7", "low"),
    ("xai", "grok-3-mini"): ("grok-4.7", None),
    ("xai", "grok-2"): ("grok-4.7", "low"),
    ("xai", "grok-2-1212"): ("grok-4.7", "low"),
    ("moonshot", "moonshot-v1-8k"): ("kimi-k3.1-pro", "low"),
    ("moonshot", "moonshot-v1-32k"): ("kimi-k3.1-pro", "low"),
    ("moonshot", "moonshot-v1-128k"): ("kimi-k3.1-pro", "low"),
    ("moonshot", "moonshot-v1-auto"): ("kimi-k3.1-pro", "low"),
    ("moonshot", "kimi-latest"): ("kimi-k3.1-pro", "low"),
    ("moonshot", "kimi-k2.5"): ("kimi-k3.1-pro", "low"),
    ("moonshot", "kimi-k2-0905-preview"): ("kimi-k3.1-pro", "low"),
    ("moonshot", "kimi-k2-0711-preview"): ("kimi-k3.1-pro", "low"),
    ("moonshot", "kimi-k2-turbo-preview"): ("kimi-k3.1-pro", "low"),
    ("moonshot", "kimi-k2-thinking"): ("kimi-k3.1-pro", "low"),
    ("moonshot", "kimi-k2-thinking-turbo"): ("kimi-k3.1-pro", "low"),
    ("glm", "glm-4-plus"): ("glm-4.7-flash", "none"),
    ("glm", "glm-4-flash"): ("glm-4.7-flash", "none"),
    ("glm", "glm-4-air"): ("glm-4.7-flash", "none"),
}


def _format_preset_dict(p: dict[str, Any]) -> dict[str, Any]:
    """Formats raw provider preset entry into client-facing metadata dictionary."""
    return {
        "id": p["id"],
        "name": p["name"],
        "default_base_url": p["default_base_url"],
        "default_chat_model": p["default_chat_model"],
        "default_stt_model": p["default_stt_model"],
        "preset_models": p["preset_models"],
        "description": p["description"],
        **({"default_reasoning_effort": p["default_reasoning_effort"]} if "default_reasoning_effort" in p else {}),
    }


def list_provider_presets() -> list[dict[str, Any]]:
    """Returns a list of all built-in provider preset descriptions."""
    return [_format_preset_dict(p) for p in PROVIDER_PRESETS.values()]


def list_builtin_provider_presets() -> list[dict[str, Any]]:
    """Returns enriched capability metadata for all built-in provider presets."""
    return [
        {
            "id": p["id"],
            "name": p["name"],
            "default_base_url": p["default_base_url"],
            "default_chat_model": p["default_chat_model"],
            "default_stt_model": p["default_stt_model"],
            "default_reasoning_effort": p.get("default_reasoning_effort"),
            "requires_api_key": p["id"] != "custom",
            "preset_models": list(p["preset_models"]),
            "description": p["description"],
        }
        for p in PROVIDER_PRESETS.values()
    ]


def get_provider_preset(provider_id: str) -> dict[str, Any] | None:
    """Retrieves preset information for a specific provider ID."""
    p = PROVIDER_PRESETS.get(provider_id.lower())
    if not p:
        return None
    return _format_preset_dict(p)


# Derived from PROVIDER_PRESETS so provider metadata and adapter routing
# can never drift apart.
ADAPTER_CLASS_MAP: dict[str, tuple[type[BaseLLMAdapter], str]] = {
    pid: (p["adapter_class"], p["default_base_url"])
    for pid, p in PROVIDER_PRESETS.items()
}


def _get_config_attr(config: Any, key: str, default: Any = None) -> Any:
    """Retrieves an attribute or key from a config dictionary or object."""
    if isinstance(config, dict):
        return config.get(key, default)
    return getattr(config, key, default)


def _resolve_provider_request(
    provider_id_or_config: str | dict[str, Any] | Any,
    api_key: str | None,
    base_url: str | None,
    kwargs: dict[str, Any],
) -> tuple[str, str, str | None]:
    """Normalizes provider id, api key, and base url from id/dict/object config."""
    provider_id = "openai"
    key = api_key or ""
    url = base_url

    if isinstance(provider_id_or_config, str):
        provider_id = provider_id_or_config.lower()
    elif isinstance(provider_id_or_config, dict) or hasattr(provider_id_or_config, "id"):
        cfg = provider_id_or_config
        p_type = _get_config_attr(cfg, "provider_type") or _get_config_attr(cfg, "id", "openai")
        provider_id = str(p_type).lower()
        key = key or _get_config_attr(cfg, "api_key", "")
        url = url or _get_config_attr(cfg, "api_base_url") or _get_config_attr(cfg, "base_url")
        custom_headers = _get_config_attr(cfg, "custom_headers")
        if custom_headers and "custom_headers" not in kwargs:
            kwargs["custom_headers"] = custom_headers

    return provider_id, key, url


def get_llm_adapter(
    provider_id_or_config: str | dict[str, Any] | Any,
    api_key: str | None = None,
    base_url: str | None = None,
    **kwargs: Any,
) -> BaseLLMAdapter:
    """
    Factory function instantiating appropriate LLM adapter based on provider ID or config.
    """
    provider_id, key, url = _resolve_provider_request(provider_id_or_config, api_key, base_url, kwargs)
    kwargs.setdefault("provider_id", provider_id)
    if not isinstance(provider_id_or_config, str):
        reasoning_effort = _get_config_attr(provider_id_or_config, "reasoning_effort")
        if reasoning_effort is not None:
            kwargs.setdefault("reasoning_effort", reasoning_effort)

    preset = PROVIDER_PRESETS.get(provider_id)
    if preset and "default_model" not in kwargs:
        kwargs["default_model"] = preset.get("default_chat_model")

    if provider_id in ADAPTER_CLASS_MAP:
        adapter_cls, default_url = ADAPTER_CLASS_MAP[provider_id]
        target_url = url or default_url
        return adapter_cls(api_key=key, base_url=target_url, **kwargs)

    # Fallback to general OpenAI-compatible adapter
    target_url = url or "https://api.openai.com/v1"
    return OpenAICompatibleLLMAdapter(api_key=key, base_url=target_url, **kwargs)

