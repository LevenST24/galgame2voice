"""
Core error types, diagnostic result models, and code normalization helpers.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any


RETRYABLE_DIAGNOSTIC_CODES = frozenset({
    "NETWORK_TIMEOUT",
    "CONNECTION_RESET",
    "NETWORK_CONNECTION_FAILED",
    "BAD_GATEWAY",
    "SERVER_OVERLOADED",
    "RATE_LIMIT",
    "QWEN_RATE_LIMIT",
    "OPENAI_RATE_LIMIT",
    "ANTHROPIC_RATE_LIMIT",
    "GEMINI_RATE_LIMIT",
    "STREAM_INCOMPLETE",
    "EMPTY_REPLY",
})

_DIAGNOSTIC_CODE_ALIASES: dict[str, str] = {
    "API_KEY_MISSING": "MISSING_API_KEY",
    "AUTH_FAILED": "AUTH_INVALID_KEY",
    "OPENAI_AUTH_FAILED": "AUTH_INVALID_KEY",
    "ANTHROPIC_AUTH_FAILED": "AUTH_INVALID_KEY",
    "XAI_AUTH_FAILED": "AUTH_INVALID_KEY",
    "GEMINI_KEY_INVALID": "AUTH_INVALID_KEY",
    "FORBIDDEN": "AUTH_FORBIDDEN",
    "XAI_FORBIDDEN": "AUTH_FORBIDDEN",
    "GEMINI_PERMISSION_DENIED": "AUTH_FORBIDDEN",
    "GEMINI_REGION_RESTRICTED": "AUTH_FORBIDDEN",
    "OPENAI_QUOTA_EXCEEDED": "QUOTA_EXCEEDED",
    "XAI_QUOTA_EXCEEDED": "QUOTA_EXCEEDED",
}


def normalize_diagnostic_code(error_code: str | None) -> str:
    """Normalizes provider or runtime error codes into stable UPPER_SNAKE_CASE diagnostic codes."""
    raw = re.sub(r"[^A-Za-z0-9]+", "_", (error_code or "").strip()).strip("_").upper()
    return _DIAGNOSTIC_CODE_ALIASES.get(raw, raw) if raw else "PROVIDER_ERROR"


def is_retryable_diagnostic_code(diagnostic_code: str | None) -> bool:
    """Returns True only for transient faults that can be retried directly without configuration edits."""
    return bool(diagnostic_code and diagnostic_code.strip().upper() in RETRYABLE_DIAGNOSTIC_CODES)


@dataclass
class DiagnosticResult:
    """Structured diagnostic representation of provider or runtime errors with user guidance."""

    error_code: str
    message: str
    guidance: str
    status_code: int | None = None
    raw_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        diagnostic_code = normalize_diagnostic_code(self.error_code)
        return {
            "error": self.message,
            "diagnostic": self.guidance,
            "error_code": self.error_code,
            "status_code": self.status_code,
            "diagnostic_code": diagnostic_code,
            "summary_zh": self.message,
            "action_zh": self.guidance,
            "retryable": is_retryable_diagnostic_code(diagnostic_code),
        }


CONTENT_FILTER_FINISH_REASONS = (
    "content_filter", "SAFETY", "RECITATION", "BLOCKLIST",
    "PROHIBITED_CONTENT", "SPII", "refusal", "sensitive",
)
EMPTY_REPLY_CONTENT_FILTERED = "模型输出触发了服务商内容安全过滤，未能生成回复。可以调整表达后重试或更换模型。"
STREAM_TRUNCATED_CONTENT_FILTERED = "模型输出触发了服务商内容安全过滤，回复未能完整生成。可以调整表达后重试或更换模型。"
STREAM_TRUNCATED_ON_LENGTH = "模型输出达到最大长度限制，回复未能完整生成。建议调大「最大生成长度」或降低「思考强度」。"
EMPTY_REPLY_STOPPED_ON_LENGTH = (
    "模型把生成长度用完了，却没有写出回复，通常是思考占满了额度。"
    "可以在「设置中心 → 对话模型」里把「思考强度」调低，或在「角色与会话 → 对话高级参数」里调大「最大生成长度」。"
)
EMPTY_REPLY_UNREADABLE = "模型这次写的回复格式乱了，没能读出台词。可以重新发送；经常这样的话，换一个更大的模型会更稳定。"
EMPTY_REPLY_DEFAULT = "模型这次没有返回任何内容，可以重新发送或换个模型试试。"


class EmptyReplyError(ValueError):
    """Raised when the LLM finishes generating without producing visible reply text."""

    def __init__(self, message: str | None = None, *, stopped_on_length: bool | None = None):
        if stopped_on_length is None:
            stopped_on_length = message == EMPTY_REPLY_STOPPED_ON_LENGTH
        if not message:
            message = EMPTY_REPLY_STOPPED_ON_LENGTH if stopped_on_length else EMPTY_REPLY_DEFAULT
        super().__init__(message)
        self.stopped_on_length = stopped_on_length


class StreamIncompleteError(RuntimeError):
    """Raised when an SSE stream ends abruptly without any terminal signal ([DONE] or finish_reason)."""

    is_truncation: bool = True

    def __init__(self, message: str = "上游模型连接意外中断，回复未能完整结束。可以重新发送尝试重试。"):
        super().__init__(message)


class StreamTruncatedError(RuntimeError):
    """Raised when an SSE stream is truncated by length/max_tokens limit."""

    is_truncation: bool = True

    def __init__(
        self,
        message: str = STREAM_TRUNCATED_ON_LENGTH,
        *,
        stopped_on_length: bool = True,
    ):
        super().__init__(message)
        self.stopped_on_length = stopped_on_length


class RateLimitedError(RuntimeError):
    """An HTTP 429 from the model provider, with the wait it asked for when it sent one."""

    def __init__(self, message: str, *, retry_after_s: float | None = None):
        super().__init__(message)
        self.retry_after_s = retry_after_s


class ConfigurationSelectionError(ValueError):
    """A requested identity is missing or ambiguous, before any inference."""

    def __init__(self, message: str, *, error_code: str, status_code: int = 404):
        super().__init__(message)
        self.error_code = error_code
        self.status_code = status_code


WEBPAGE_ENDPOINT_SUMMARY_ZH = "当前「接口地址」返回的是网页，不是模型接口"
WEBPAGE_ENDPOINT_ACTION_ZH = (
    "可能填成了官网首页或控制台页面；请在「设置中心 → 对话模型」把「接口地址」改成服务商文档里的 API 地址（通常以 /v1 结尾）。"
)


class WebpageEndpointError(ValueError):
    """Raised when an LLM endpoint returns an HTML webpage instead of an API response."""

    def __init__(self, url: str = "") -> None:
        detail = f" ({url})" if url else ""
        super().__init__(f"{WEBPAGE_ENDPOINT_SUMMARY_ZH}{detail}：{WEBPAGE_ENDPOINT_ACTION_ZH}")
        self.url = url
        self.status_code = 200


_CONFIGURATION_SELECTION_GUIDANCE: dict[str, tuple[str, str]] = {
    "PROVIDER_NOT_FOUND": ("指定的模型服务配置不存在", "请打开「设置中心 → 对话模型」重新选择并启用可用的模型服务。"),
    "PICTURE_UNSUPPORTED": (
        "当前的对话模型没有收下这张图片",
        "这个模型可能看不了图。请在「设置中心 → 对话模型」换一个能看图的模型再重试，或者在「对话记录」里点「改这句」，只把文字发出去。",
    ),
    "VOICE_PROFILE_NOT_FOUND": ("所选角色音色已不存在", "请打开「设置中心 → 角色与会话」重新选择可用的角色或自定义音色。"),
    "VOICE_PROFILE_AMBIGUOUS": ("存在重名的角色音色配置", "请打开「设置中心 → 角色与会话」明确选择要使用的具体音色。"),
}
