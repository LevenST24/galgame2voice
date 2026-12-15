"""
Built-in provider preset metadata, URL matching, balance, and retry helpers.

This module intentionally stays free of ``galgame2voice.adapters`` imports so
``galgame2voice.utils`` never forms a circular dependency with the adapter layer.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any
from urllib.parse import urlparse


@dataclass(frozen=True)
class DiagnosticMatch:
    """Matched diagnostic classification prior to raw-error attachment."""

    error_code: str
    message: str
    guidance: str
    status_code: int | None = None


# Pure read-only built-in provider metadata shared between adapter registry and
# error diagnostics without coupling utils to adapter implementations.
BUILTIN_PROVIDER_METADATA: dict[str, dict[str, Any]] = {
    "gemini": {
        "id": "gemini",
        "name": "Google Gemini",
        "default_base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "default_chat_model": "gemini-3.8-flash",
        "default_stt_model": "",
        "default_reasoning_effort": "low",
        "preset_models": ("gemini-3.8-flash", "gemini-3.5-flash-lite"),
        "description": "Google Gemini 官方 OpenAI 兼容接口（Gemini 3.8 Flash / 3.5 Flash-Lite）",
    },
    "openai": {
        "id": "openai",
        "name": "OpenAI",
        "default_base_url": "https://api.openai.com/v1",
        "default_chat_model": "gpt-6-luna",
        "default_stt_model": "whisper-1",
        "default_reasoning_effort": "none",
        "preset_models": ("gpt-6-luna", "gpt-6.1-sol"),
        "description": "OpenAI 官方 API（GPT-6 Luna / GPT-6.1 Sol，Whisper 语音识别）",
    },
    "deepseek": {
        "id": "deepseek",
        "name": "DeepSeek",
        "default_base_url": "https://api.deepseek.com",
        "default_chat_model": "deepseek-flash",
        "default_stt_model": "",
        "default_reasoning_effort": "none",
        "preset_models": ("deepseek-flash", "deepseek-v4-pro"),
        "description": "DeepSeek 官方 API（deepseek-flash 与 deepseek-v4-pro）",
    },
    "anthropic": {
        "id": "anthropic",
        "name": "Anthropic Claude",
        "default_base_url": "https://api.anthropic.com/v1",
        "default_chat_model": "claude-sonnet-5-5",
        "default_stt_model": "",
        "default_reasoning_effort": "none",
        "preset_models": ("claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5-5"),
        "description": "Anthropic Claude 官方 API（Sonnet 5.5 / Haiku 5.5 / Opus 5.5）",
    },
    "xai": {
        "id": "xai",
        "name": "xAI (Grok)",
        "default_base_url": "https://api.x.ai/v1",
        "default_chat_model": "grok-4.7",
        "default_stt_model": "",
        "default_reasoning_effort": "low",
        "preset_models": ("grok-4.7", "grok-4.20-0309-non-reasoning"),
        "description": "xAI Grok 官方 API（grok-4.7；不思考、回得更快的 grok-4.20 non-reasoning）",
    },
    "glm": {
        "id": "glm",
        "name": "智谱 GLM",
        "default_base_url": "https://open.bigmodel.cn/api/paas/v4",
        "default_chat_model": "glm-4.7-flash",
        "default_stt_model": "",
        "default_reasoning_effort": "none",
        "preset_models": ("glm-4.7-flash", "glm-4.7-flashx", "glm-5.3-flash", "glm-5.3"),
        "description": "智谱 BigModel 官方 API（免费的 GLM-4.7-Flash / 高速版 FlashX / GLM-5.3 系列）",
    },
    "qwen": {
        "id": "qwen",
        "name": "通义千问 (Qwen)",
        "default_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "default_chat_model": "qwen-max-latest",
        "default_stt_model": "qwen-audio-asr",
        "preset_models": ("qwen-max-latest", "qwen-plus-latest", "qwen-turbo-latest", "qwen-long"),
        "description": "阿里云百炼 DashScope 通义千问 Qwen Max / Plus / Turbo 系列",
    },
    "custom": {
        "id": "custom",
        "name": "自定义 / 本地模型 (Ollama / vLLM)",
        "default_base_url": "http://127.0.0.1:11434/v1",
        "default_chat_model": "deepseek-r1:latest",
        "default_stt_model": "",
        "preset_models": ("deepseek-r1:latest", "qwen3:latest", "llama3.1:latest", "gemma3:latest"),
        "description": "本地或私有部署的 OpenAI 兼容推理服务 (Ollama, vLLM, LMStudio)",
    },
    "siliconflow": {
        "id": "siliconflow",
        "name": "SiliconFlow 硅基流动",
        "default_base_url": "https://api.siliconflow.cn/v1",
        "default_chat_model": "deepseek-ai/DeepSeek-V3",
        "default_stt_model": "FunAudioLLM/SenseVoiceSmall",
        "preset_models": (
            "deepseek-ai/DeepSeek-V3",
            "Qwen/Qwen2.5-72B-Instruct",
            "THUDM/glm-4-9b-chat",
        ),
        "description": "硅基流动聚合推理平台 (DeepSeek-V3, Qwen2.5 系列)",
    },
    "moonshot": {
        "id": "moonshot",
        "name": "Moonshot 月之暗面 (Kimi)",
        "default_base_url": "https://api.moonshot.cn/v1",
        "default_chat_model": "kimi-k3.1-pro",
        "default_stt_model": "",
        "default_reasoning_effort": "low",
        "preset_models": ("kimi-k3.1-pro", "kimi-k3.1-pro-highspeed", "kimi-k3"),
        "description": "月之暗面 Kimi 官方 API（Kimi K3.1 Pro / 高速版 / K3）",
    },
}


def get_provider_display_name(provider_id: str | None) -> str:
    """Returns the built-in display name for a provider ID, or empty string if unknown."""
    if not provider_id:
        return ""
    meta = BUILTIN_PROVIDER_METADATA.get(str(provider_id).strip().lower())
    return str(meta["name"]) if meta else ""


def get_provider_default_chat_model(provider_id: str | None) -> str | None:
    """Returns the built-in default chat model for a provider ID, if any."""
    if not provider_id:
        return None
    meta = BUILTIN_PROVIDER_METADATA.get(str(provider_id).strip().lower())
    model = meta.get("default_chat_model") if meta else None
    return str(model).strip() if model else None


def extract_url_hostname(raw_url: str | None) -> str | None:
    """Extracts a normalized lowercase hostname from a raw URL or host/path string."""
    if not raw_url:
        return None
    raw = str(raw_url).strip()
    if not raw:
        return None
    host = urlparse(raw if "://" in raw else f"https://{raw}").hostname
    return host.lower().rstrip(".") if host else None


def _host_matches(host: str, target: str) -> bool:
    return host == target or host.endswith(f".{target}")


def resolve_preset_default_model_by_url(base_url: str | None) -> str | None:
    """Resolves a built-in preset's default_chat_model from a base URL hostname."""
    host = extract_url_hostname(base_url)
    if not host:
        return None

    candidates = [
        (extract_url_hostname(meta["default_base_url"]), str(meta["default_chat_model"]))
        for meta in BUILTIN_PROVIDER_METADATA.values()
        if meta["id"] != "custom" and meta.get("default_base_url") and meta.get("default_chat_model")
    ]

    for preset_host, default_model in candidates:
        if preset_host and _host_matches(host, preset_host):
            return default_model

    for preset_host, default_model in candidates:
        if preset_host and "." in preset_host:
            domain = ".".join(preset_host.rsplit(".", 2)[-2:])
            if _host_matches(host, domain):
                return default_model

    return None


# Phrases with which providers answer HTTP 429 when the account has run out of
# money or quota rather than sending too fast (OpenAI insufficient_quota,
# Moonshot exceeded_current_quota_error, Zhipu code 1113 余额不足或无可用资源包).
# Waiting and retrying cannot fix these.
_OUT_OF_BALANCE_MARKERS: tuple[str, ...] = (
    "insufficient_quota",
    "exceeded_current_quota",
    "exceeded your current quota",
    "insufficient balance",
    "balance is insufficient",
    "insufficient_balance",
    "arrearage",
    "余额",
    "欠费",
    "充值",
    "资源包",
    # one-api and new-api relays (中转站): the key works, its token or account quota ran out.
    "额度已用尽",
    "额度不足",
    "quota is not enough",
    "insufficient_user_quota",
    "pre_consume_token_quota_failed",
)

# DashScope reports its tokens-per-minute limit with code=insufficient_quota,
# which is a transient rate limit rather than an empty account balance.
_QWEN_TPM_LIMIT_MARKER = "allocated quota exceeded, please increase your quota limit"


def is_out_of_balance(raw: str) -> bool:
    """Whether an error body says the account is out of money or quota."""
    lowered = raw.lower()
    if _QWEN_TPM_LIMIT_MARKER in lowered:
        return False
    # Gemini words its free tier's per-minute limit like an empty account, but it clears by itself.
    if "free_tier" in lowered or "resource_exhausted" in lowered:
        return False
    return any(marker in lowered for marker in _OUT_OF_BALANCE_MARKERS)


_RETRY_IN_RE = re.compile(r"please retry in (\d+(?:\.\d+)?)s", re.IGNORECASE)
_RETRY_DELAY_RE = re.compile(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', re.IGNORECASE)


def retry_delay_from_body(raw: str) -> float | None:
    """Seconds a Google API 429 body asks to wait ("Please retry in 41.29s." or RetryInfo retryDelay)."""
    match = _RETRY_IN_RE.search(raw) or _RETRY_DELAY_RE.search(raw)
    return float(match.group(1)) if match else None
