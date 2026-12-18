"""
Structured Error Diagnostics & User Guidance for galgame2voice.
Intercepts provider HTTP errors, authentication failures, and network transport faults,
translating them into user-friendly Chinese diagnostic recommendations.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import html
import math
import re
from typing import Any, Callable
from urllib.parse import urlsplit

from galgame2voice.utils.http_client import environment_proxy_for, is_local_or_lan_url
from galgame2voice.utils.logger import MaskingFilter
from galgame2voice.utils.provider_diagnostics import (
    DiagnosticMatch,
    diagnose_provider_specific,
    diagnose_qwen_quota,
    get_provider_display_name,
    is_out_of_balance as is_out_of_balance,
    retry_delay_from_body as retry_delay_from_body,
)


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
    "VOICE_PROFILE_NOT_FOUND": ("所选角色音色已不存在", "请打开「设置中心 → 角色与会话」重新选择可用的角色或自定义音色。"),
    "VOICE_PROFILE_AMBIGUOUS": ("存在重名的角色音色配置", "请打开「设置中心 → 角色与会话」明确选择要使用的具体音色。"),
}


def format_provider_error(
    provider_id: str | None = None,
    status_code: int | None = None,
    raw_error: Exception | str | None = None,
    api_key_configured: bool | None = None,
) -> dict[str, Any]:
    """Translates HTTP status code and raw error into structured Chinese guidance dictionary."""
    return diagnose_llm_error(
        exc_or_msg=raw_error,
        provider_id=provider_id,
        status_code=status_code,
        raw_body=str(raw_error) if not isinstance(raw_error, BaseException) else None,
        api_key_configured=api_key_configured,
    ).to_dict()


def _build_chat_payload(
    *,
    error: str,
    error_code: str,
    status_code: int | None,
    diagnostic_code: str,
    summary_zh: str,
    action_zh: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "error": error,
        "error_code": error_code,
        "status_code": status_code,
        "diagnostic_code": diagnostic_code,
        "summary_zh": summary_zh,
        "action_zh": action_zh,
        "retryable": is_retryable_diagnostic_code(diagnostic_code),
    }
    if extra:
        payload.update(extra)
    return payload


def chat_error_payload(
    exc: Exception | str | None,
    provider_id: str | None = None,
    api_key_configured: bool | None = None,
) -> dict[str, Any]:
    """SSE `error` payload for a reply the model could not produce, with Chinese guidance and stable codes."""
    if isinstance(exc, ConfigurationSelectionError):
        diagnostic_code = normalize_diagnostic_code(exc.error_code)
        msg = str(exc).strip()
        default_summary = msg if re.search(r"[\u4e00-\u9fff]", msg) else "当前模型或角色配置不可用"
        summary_zh, action_zh = _CONFIGURATION_SELECTION_GUIDANCE.get(
            diagnostic_code,
            (default_summary, "请打开「设置中心」检查对话模型与角色音色配置后重试。"),
        )
        return _build_chat_payload(
            error=str(exc), error_code=exc.error_code, status_code=exc.status_code,
            diagnostic_code=diagnostic_code, summary_zh=summary_zh, action_zh=action_zh,
        )

    if isinstance(exc, EmptyReplyError):
        if exc.stopped_on_length:
            code, summary, action = (
                "EMPTY_REPLY_LENGTH_LIMIT",
                "模型生成长度耗尽，未能输出回复",
                "请在「设置中心 → 对话模型」中调低「思考强度」，或在「角色与会话 → 对话高级参数」中调大「最大生成长度」后重试。",
            )
        elif str(exc) == EMPTY_REPLY_CONTENT_FILTERED:
            code, summary, action = (
                "EMPTY_REPLY_CONTENT_FILTERED",
                "模型输出触发了服务商内容安全过滤",
                "请调整对话表达后重试，或切换其他模型。",
            )
        else:
            code, summary, action = (
                "EMPTY_REPLY",
                "模型本次未返回任何可见回复",
                "可以直接重新发送重试，或切换其他模型试试。",
            )
        return _build_chat_payload(
            error=str(exc), error_code="empty_reply", status_code=200,
            diagnostic_code=code, summary_zh=summary, action_zh=action, extra={"kind": "empty_reply"},
        )

    if isinstance(exc, StreamIncompleteError):
        return _build_chat_payload(
            error=str(exc), error_code="stream_incomplete", status_code=200,
            diagnostic_code="STREAM_INCOMPLETE",
            summary_zh="上游模型连接意外中断，回复未完整结束",
            action_zh="无需修改配置，可直接重新发送尝试重试。",
            extra={"diagnostic": str(exc)},
        )

    if isinstance(exc, StreamTruncatedError):
        if exc.stopped_on_length:
            diag_code, err_code, summary, action = (
                "STREAM_TRUNCATED_ON_LENGTH",
                "stream_truncated_on_length",
                "模型输出达到最大长度限制，回复未完整生成",
                "建议在「角色与会话 → 对话高级参数」中调大「最大生成长度」，或在「设置中心 → 对话模型」中调低「思考强度」。",
            )
        else:
            diag_code, err_code, summary, action = (
                "STREAM_TRUNCATED_CONTENT_FILTERED",
                "stream_truncated_content_filtered",
                "模型输出触发内容安全过滤，回复未完整生成",
                "建议调整对话表达后重试，或切换其他模型。",
            )
        return _build_chat_payload(
            error=str(exc), error_code=err_code, status_code=200,
            diagnostic_code=diag_code, summary_zh=summary, action_zh=action, extra={"diagnostic": str(exc)},
        )

    diag = _with_retry_wait(
        diagnose_llm_error(exc, provider_id=provider_id, api_key_configured=api_key_configured),
        exc,
    )
    diag_dict = diag.to_dict()
    return _build_chat_payload(
        error=f"{diag.message}：{diag.guidance}",
        error_code=diag.error_code,
        status_code=diag.status_code,
        diagnostic_code=diag_dict["diagnostic_code"],
        summary_zh=diag_dict["summary_zh"],
        action_zh=diag_dict["action_zh"],
    )


def _with_retry_wait(diag: DiagnosticResult, exc: Exception | str | None) -> DiagnosticResult:
    """Names the wait a rate-limited provider asked for, so the player knows when to resend."""
    if not isinstance(exc, BaseException) or not normalize_diagnostic_code(diag.error_code).endswith("RATE_LIMIT"):
        return diag
    wait_s = next(
        (e.retry_after_s for e in _unwrap_exception_chain(exc) if isinstance(e, RateLimitedError) and e.retry_after_s),
        None,
    )
    if not wait_s:
        return diag
    wait = f"约 {math.ceil(wait_s)} 秒后重试"
    guidance = diag.guidance.replace("请稍候重试", f"请{wait}", 1)
    if wait not in guidance:
        guidance = f"请{wait}。{guidance}"
    return replace(diag, guidance=guidance)


def _unwrap_exception_chain(exc: BaseException) -> list[BaseException]:
    """Traverses __cause__, __context__, and ExceptionGroup sub-exceptions."""
    chain: list[BaseException] = []
    stack: list[BaseException] = [exc]
    visited: set[int] = set()
    while stack:
        curr = stack.pop()
        if id(curr) in visited:
            continue
        visited.add(id(curr))
        chain.append(curr)
        sub_exceptions = getattr(curr, "exceptions", None)
        if isinstance(sub_exceptions, tuple):
            stack.extend(e for e in reversed(sub_exceptions) if isinstance(e, BaseException))
        nxt = curr.__cause__ or curr.__context__
        if nxt is not None:
            stack.append(nxt)
    return chain


_HTML_TAG_MARKERS = (
    "<!doctype", "<html", "<head", "<body", "<title", "<center",
    "<h1", "<h2", "<h3", "</h", "</p>", "</div>", "</span>",
    "</table", "<script", "<style",
)


def _clean_html_text(text: str) -> str:
    """Strips HTML markup and extracts title if present to avoid leaking raw HTML tags."""
    if not text or not any(tag in text.lower() for tag in _HTML_TAG_MARKERS):
        return text

    cleaned = re.sub(r"<!--.*?-->", " ", text, flags=re.DOTALL)
    cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", cleaned, flags=re.IGNORECASE | re.DOTALL)

    title_match = re.search(r"<title[^>]*>(.*?)</title>", cleaned, re.IGNORECASE | re.DOTALL)
    if title_match:
        title_content = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", title_match.group(1)))).strip()
        if title_content:
            html_start = re.search(r"(<!doctype|<html|<head|<body|<title)", text, re.IGNORECASE)
            if html_start and html_start.start() > 0:
                prefix = re.sub(r"\s+", " ", text[:html_start.start()]).strip()
                if prefix:
                    return f"{prefix} {title_content}".strip()
            return title_content

    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", cleaned))).strip()


_VALID_STATUS_CODES = frozenset({401, 402, 403, 429, 404, 400, 408, 500, 502, 503, 504, 524, 529})
_SECONDARY_STATUS_SCAN_ORDER = (524, 500, 502, 504, 503, 529, 402, 429, 401, 403, 404, 400, 408)
_EXPLICIT_STATUS_RE = re.compile(
    r"(?:"
    r"\bstatus(?:[\s_]+code)?[:\s=]+['\"]?(\d{3})\b|"
    r"\bhttp(?:/[0-9.]+)?\s+['\"]?(\d{3})\b|"
    r"\bcode[:\s=]+['\"]?(\d{3})\b|"
    r"\berror(?:[\s_]+code)?[:\s=]+['\"]?(\d{3})\b|"
    r"\((\d{3})\)|\[(\d{3})\]|"
    r"<(?:title|h1)[^>]*>(?:error\s+)?(\d{3})\b|"
    r"^(\d{3})(?:[\s:]|$)"
    r")",
    re.IGNORECASE,
)


def _extract_status_code(status_code: int | None, raw_lower: str) -> int | None:
    if status_code is not None:
        return status_code

    for match in _EXPLICIT_STATUS_RE.finditer(raw_lower):
        matched = next((int(g) for g in match.groups() if g is not None), None)
        if matched in _VALID_STATUS_CODES:
            return matched

    for code in _SECONDARY_STATUS_SCAN_ORDER:
        patterns = (
            f"{code} a timeout occurred", f"{code} bad gateway",
            f" {code} ", f" {code}:", f"'{code}'", f'"{code}"',
        )
        if any(pat in raw_lower for pat in patterns):
            return code
    return None


@dataclass(frozen=True)
class _ErrorContext:
    provider_id: str
    raw_lower: str
    status_code: int | None
    exc_chain: tuple[BaseException, ...]
    exc_types: tuple[str, ...]
    api_key_configured: bool | None


@dataclass(frozen=True)
class _MatchRule:
    error_code: str
    message: str
    guidance: str
    predicate: Callable[[_ErrorContext], bool]
    status_code: int | None = None
    override_status: bool = False

    def __call__(self, ctx: _ErrorContext) -> DiagnosticMatch | None:
        if not self.predicate(ctx):
            return None
        resolved = self.status_code if self.override_status else (ctx.status_code or self.status_code)
        return DiagnosticMatch(self.error_code, self.message, self.guidance, resolved)


def _has(ctx: _ErrorContext, markers: tuple[str, ...]) -> bool:
    return any(marker in ctx.raw_lower for marker in markers)


def _has_exc(ctx: _ErrorContext, markers: tuple[str, ...]) -> bool:
    return any(marker in exc_type for exc_type in ctx.exc_types for marker in markers)


_LOCAL_HOST_MARKERS = ("127.0.0.1", "localhost", "::1")
_UNICODE_KEY_MARKERS = ("unicodeencodeerror", "'ascii' codec can't encode", "'latin-1' codec can't encode")
_PRIVATE_ENDPOINT_MARKERS = ("ssrf/dns-rebinding", "允许连接本机或局域网的模型服务", "允许私网 llm 端点")
_LOCAL_TIMEOUT_MARKERS = ("timed out", "timeouterror", "readtimeout", "connecttimeout")
_MISSING_KEY_AUTH_MARKERS = ("authentication", "unauthorized", "api key", "401")
_REASONING_PARAM_MARKERS = (
    "reasoning_effort", "thinking level", "thinkingconfig", "thinking_config",
    "output_config", '"thinking"', "'thinking'", "thinking.", "thinking:",
)
_PARAM_REJECTED_MARKERS = (
    "not supported", "unsupported", "invalid", "unknown", "unrecognized", "not allowed", "not permitted",
)
_TIMEOUT_MARKERS = ("timeouterror", "timed out", "readtimeout", "connecttimeout", "a timeout occurred", "524 timeout")
_READ_TIMEOUT_MARKERS = ("readtimeout", "read timeout", "reading stream", "read operation timed out")
_GATEWAY_524_MARKERS = ("524 timeout", "a timeout occurred", " 524 ", "(524)", "'524'", '"524"')
# Adapter errors such as "status 404: ..." name the status in text even when no status code was resolved.
_ENDPOINT_404_MARKERS = (" 404 ", "status 404", "(404)")
_REFUSED_MARKERS = ("10061", "connection refused", "refused")
_DNS_MARKERS = ("getaddrinfo failed", "dns", "nodename nor servname provided")
_RESET_TYPES = (
    "connectionreseterror", "connectionabortederror", "remoteprotocolerror",
    "readerror", "writeerror", "brokenpipeerror", "remotedisconnected", "incompleteread",
)
_RESET_PHRASES = (
    "connection reset", "connection abort", "peer closed connection",
    "server disconnected", "remote end closed connection", "incomplete chunked read",
)
_RESET_TEXT_RE = re.compile(
    r"\b(?:" + "|".join(_RESET_TYPES) + r"|(?:winerror|errno|error)\s+1005[34])\b",
    re.ASCII,
)
_OVERLOAD_MARKERS = ("overloaded", "overload", "过载", "繁忙", "temporarily unavailable", "service unavailable", "capacity")
_MODEL_NOT_FOUND_PHRASES = ("model_not_found", "model not found", "model not exist", "unknown model", "no such model")
_NOT_FOUND_MARKERS = (
    "not found", "not_found", "does not exist", "unknown model",
    "no such model", "不存在", "找不到", "未找到", "无此模型", "无可用渠道",
)
_MAX_TOKENS_TOO_LARGE_MARKERS = (
    "max_tokens is too large",
    "invalid max_tokens value",
    "range of max_tokens",
    "tokens': integer above maximum value",
    "maximum allowed number of output tokens",
)
_CONTEXT_LENGTH_MARKERS = (
    "context_length_exceeded", "maximum context length", "context length", "context window",
    "prompt is too long", "too many tokens", "exceeds maximum context", "exceeds the maximum token",
    "exceeds maximum token", "exceeds the maximum number of tokens", "exceeds maximum number of tokens",
    "token count exceeds", "token limit exceeded", "exceeded model token limit",
    "range of input length", "max_seq_len", "prompt 超长", "maximum prompt length", "exceed context limit",
)
_CONTEXT_ZH_LIMIT_MARKERS = ("超出", "超限", "过长", "上限", "限制")
_CONTENT_REJECTED_MARKERS = (
    "content exists risk", "considered high risk", "content_policy_violation",
    "rejected as a result of our safety system", "violating our usage policy",
    "responsibleaipolicyviolation", "datainspectionfailed", "data_inspection_failed",
    "inappropriate content", "不安全或敏感内容", "敏感内容", "内容安全",
)
_LOW_CREDIT_MARKERS = ("credit balance is too low", "out of credits", "payment required")
_RATE_LIMIT_MARKERS = ("rate_limit", "rate limit", "too many requests", "too_many_requests")


def refused_by_local_service(exc: BaseException, url: str) -> bool:
    """Whether nothing listens at the address on this machine or the LAN that ``url`` had to reach.

    That address is the service itself, or the ambient proxy a remote ``url`` goes through. A model
    server or proxy that is not running does not start during the seconds a retry waits.
    """
    if not any(isinstance(e, ConnectionRefusedError) for e in _unwrap_exception_chain(exc)):
        return False
    if is_local_or_lan_url(url):
        return True
    proxy = environment_proxy_for(url)
    return bool(proxy) and is_local_or_lan_url(proxy)


def _refusing_environment_proxy(exc_chain: tuple[BaseException, ...]) -> str | None:
    """Names the ambient/system proxy (host:port) a refused remote request went through, if any."""
    for exc in exc_chain:
        if type(exc).__name__ != "ConnectError":
            continue
        try:
            url = str(exc.request.url)  # type: ignore[attr-defined]
        except Exception:
            continue
        if is_local_or_lan_url(url):
            return None
        proxy = environment_proxy_for(url)
        if not proxy:
            return None
        try:
            parts = urlsplit(proxy)
            host = parts.hostname
            if not host:
                return None
            if ":" in host:
                host = f"[{host}]"
            return f"{host}:{parts.port}" if parts.port else host
        except ValueError:
            return None
    return None


def _diagnose_local_configuration(ctx: _ErrorContext) -> DiagnosticMatch | None:
    """Failures caused by this console's own settings rather than by the provider."""
    if any(isinstance(e, UnicodeEncodeError) for e in ctx.exc_chain) or _has(ctx, _UNICODE_KEY_MARKERS):
        return DiagnosticMatch(
            "AUTH_INVALID_KEY",
            "API 密钥包含中文或无效字符",
            "API 密钥只能包含英文、数字和常见英文符号。请到「设置中心 → 对话模型」删掉密钥里的中文或全角字符，重新完整粘贴后点「保存并启用此模型」。",
        )
    if _has(ctx, _PRIVATE_ENDPOINT_MARKERS):
        return DiagnosticMatch(
            "PRIVATE_ENDPOINT_BLOCKED",
            "模型地址指向本机或局域网，当前未允许连接",
            "如果这是你信任的本地模型（如 Ollama、LM Studio），或正在使用代理软件的 TUN 模式，"
            "请在「设置中心 → 对话模型」勾选「允许连接本机或局域网的模型服务」后重试；否则请改用服务商提供的公网地址。",
        )
    auth_failure = not _has(ctx, _LOCAL_TIMEOUT_MARKERS) and _has(ctx, _MISSING_KEY_AUTH_MARKERS)
    if "api key is not configured" in ctx.raw_lower or (ctx.api_key_configured is False and auth_failure):
        name = get_provider_display_name(ctx.provider_id)
        return DiagnosticMatch(
            "API_KEY_MISSING",
            f"尚未填写{f'「{name}」的' if name else ''} API Key",
            "请到「设置中心 → 对话模型」填写 API 密钥，点「保存并启用此模型」后再试；"
            "使用 Ollama、LM Studio 等本地模型时，请选择「自定义 / 本地模型 (Ollama / vLLM)」。",
        )
    return None


def _diagnose_timeout(ctx: _ErrorContext) -> DiagnosticMatch | None:
    if not (ctx.status_code in (408, 504, 524) or _has_exc(ctx, ("timeout",)) or _has(ctx, _TIMEOUT_MARKERS)):
        return None
    if _has(ctx, _LOCAL_HOST_MARKERS) and (_has_exc(ctx, ("readtimeout",)) or _has(ctx, _READ_TIMEOUT_MARKERS)):
        return DiagnosticMatch(
            "NETWORK_TIMEOUT",
            "本机模型响应超时",
            "本机模型响应太慢或仍在加载。本地服务（如 Ollama / LM Studio）在首次加载模型权重到显存或生成长文本时耗时较长，请检查本地推理服务运行状态，或稍后重试。",
            ctx.status_code or 408,
        )
    if ctx.status_code == 524 or _has(ctx, _GATEWAY_524_MARKERS):
        return DiagnosticMatch(
            "NETWORK_TIMEOUT",
            "网关连接超时",
            "反向代理网关等待上游模型服务响应超时。若正在使用推理模型，长思考可能超出了网关时限；可在「设置中心 → 对话模型」调低「思考强度」或稍后重试。",
            524,
        )
    return DiagnosticMatch(
        "NETWORK_TIMEOUT",
        "网络连接超时",
        "连接提供商服务器超时。海外模型服务（如 Google / OpenAI / xAI）在国内网络直连通常受阻，请确保本地代理客户端（如 Clash / v2rayN）正在运行，或在「设置中心 → 对话模型」将「接口地址」改为支持该服务的中转反向代理地址。",
        ctx.status_code or 408,
    )


def _diagnose_connection_refused(ctx: _ErrorContext) -> DiagnosticMatch | None:
    if not _has(ctx, _REFUSED_MARKERS):
        return None
    proxy = _refusing_environment_proxy(ctx.exc_chain)
    if proxy:
        return DiagnosticMatch(
            "NETWORK_CONNECTION_FAILED",
            "代理连接失败",
            f"系统代理（或代理环境变量）指向 {proxy}，但该端口拒绝连接。请检查 Clash / v2rayN 是否在运行，或关闭残留的系统代理后直接重试（无需重启程序）。",
            ctx.status_code or 502,
        )
    is_local = _has(ctx, _LOCAL_HOST_MARKERS)
    return DiagnosticMatch(
        "CONNECTION_REFUSED",
        "本机模型服务未启动" if is_local else "网络连接被拒绝",
        (
            "本机模型服务没有运行或端口不对。使用 Ollama / LM Studio 时请先启动它（Ollama 默认端口 11434，LM Studio 默认 1234），再到「设置中心 → 对话模型」核对「接口地址」的端口后重试。"
            if is_local
            else "目标地址或本地反向代理端口未开放。请在「设置中心 → 对话模型」检查「接口地址」拼写及端口配置，若使用本地反向代理请确认代理软件已启动且监听相应端口。"
        ),
        ctx.status_code or 502,
    )


def _is_connection_reset(ctx: _ErrorContext) -> bool:
    if _has_exc(ctx, _RESET_TYPES):
        return True
    is_upstream_4xx = ctx.status_code is not None and 400 <= ctx.status_code < 500
    return not is_upstream_4xx and (_has(ctx, _RESET_PHRASES) or bool(_RESET_TEXT_RE.search(ctx.raw_lower)))


def _diagnose_generic_rate_limit(ctx: _ErrorContext) -> DiagnosticMatch | None:
    if not (ctx.status_code == 429 or (ctx.status_code is None and _has(ctx, _RATE_LIMIT_MARKERS))):
        return None
    if ctx.status_code == 429 and (
        "quota" in ctx.raw_lower or "balance" in ctx.raw_lower or is_out_of_balance(ctx.raw_lower)
    ):
        return DiagnosticMatch(
            "QUOTA_EXCEEDED",
            "账户额度已耗尽",
            "当前账户可用额度已用尽或免费额度已过期。请登录提供商开发者控制台检查账单与充值余额。",
            429,
        )
    return DiagnosticMatch(
        "RATE_LIMIT",
        "请求频率超限",
        "请求过于频繁，超出了当前账户的频率或字数限额。请稍候重试，或在「角色与会话 → 对话高级参数」中调小「最大生成长度」。",
        429,
    )


_DiagnosticRule = Callable[[_ErrorContext], DiagnosticMatch | None]

_DIAGNOSTIC_PIPELINE: tuple[_DiagnosticRule, ...] = (
    _diagnose_local_configuration,
    _MatchRule(
        "PARAMETER_NOT_SUPPORTED",
        "模型参数不受支持",
        "当前服务商或所选模型不支持该参数（如思考强度）。请在「设置中心 → 对话模型」将「思考强度」设为「默认（由模型决定）」或「关闭」后重试。",
        lambda ctx: ctx.status_code == 400 and _has(ctx, _REASONING_PARAM_MARKERS) and _has(ctx, _PARAM_REJECTED_MARKERS),
        status_code=400,
        override_status=True,
    ),
    _MatchRule(
        "NETWORK_CONNECTION_FAILED",
        "代理连接失败",
        "代理软件返回异常或拒绝转发该请求。请检查代理软件（如 Clash / v2rayN）是否正常运行、节点是否可用，或关闭残留的系统代理后直接重试（无需重启程序）。",
        lambda ctx: _has_exc(ctx, ("proxyerror",)) or "proxyerror" in ctx.raw_lower,
        status_code=502,
    ),
    _diagnose_timeout,
    _diagnose_connection_refused,
    _MatchRule(
        "DNS_ERROR",
        "服务器域名解析失败",
        "无法解析「接口地址」中的服务器域名，请在「设置中心 → 对话模型」检查网址拼写，或检查本机网络连接。",
        lambda ctx: _has_exc(ctx, ("resolutionerror",)) or _has(ctx, _DNS_MARKERS),
        status_code=502,
    ),
    _MatchRule(
        "CONNECTION_RESET",
        "网络连接被中途断开或重置",
        "与模型服务的连接在传输中途中断（常见于网络波动、本地代理切换节点/重启或睡眠唤醒）。请检查网络与代理稳定性后直接重新发送重试，无需修改 API Key 或模型名称。",
        _is_connection_reset,
        status_code=502,
    ),
    # ConnectError also covers TLS failures; its type alone cannot prove a refused port.
    _MatchRule(
        "NETWORK_CONNECTION_FAILED",
        "网络连接失败",
        "无法与模型服务建立连接。请在「设置中心 → 对话模型」核对「接口地址」，并检查网络和代理软件（如 Clash / v2rayN）是否正常运行；若已关闭代理软件但系统代理还开着，请关闭系统代理后直接重试（无需重启程序）。",
        lambda ctx: _has_exc(ctx, ("connecterror",)) or "connecterror" in ctx.raw_lower,
        status_code=502,
    ),
    _MatchRule(
        "BAD_GATEWAY",
        "网关连接异常",
        "上游网关或反向代理暂时无法连接源站服务器。服务可能暂时不可用或正在维护，建议稍后重试或检查反向代理服务状态。",
        lambda ctx: ctx.status_code == 502 or "bad gateway" in ctx.raw_lower,
        status_code=502,
        override_status=True,
    ),
    # Relays (one-api/new-api) answer 503 when no channel serves the model; let MODEL_NOT_FOUND handle those.
    _MatchRule(
        "SERVER_OVERLOADED",
        "服务暂时繁忙",
        "模型服务当前过载或暂时繁忙，请稍后重试。通常无需修改配置。",
        lambda ctx: not _has(ctx, ("model_not_found", "无可用渠道"))
        and (ctx.status_code in (503, 529) or _has(ctx, _OVERLOAD_MARKERS)),
        status_code=503,
    ),
    _MatchRule(
        "MODEL_NOT_FOUND",
        "指定的模型名称不存在",
        "提供商无法识别填写的模型名称。请从官方推荐预设列表下拉选择，或核对自定义模型拼写无误。",
        lambda ctx: _has(ctx, _MODEL_NOT_FOUND_PHRASES)
        or (_has(ctx, ("model", "模型")) and _has(ctx, _NOT_FOUND_MARKERS)),
        status_code=404,
    ),
    _MatchRule(
        "ENDPOINT_NOT_FOUND",
        "接口地址未找到",
        "提供商未找到请求的接口路径。请在「设置中心 → 对话模型」检查「接口地址」配置（特别是路径部分，例如是否缺少或多写了 /v1 等后缀）。",
        lambda ctx: ctx.status_code == 404 or _has(ctx, _ENDPOINT_404_MARKERS),
        status_code=404,
        override_status=True,
    ),
    _MatchRule(
        "MAX_TOKENS_TOO_LARGE",
        "「最大生成长度」超出当前模型上限",
        "「最大生成长度」超过了当前模型单次能输出的上限。请在「角色与会话 → 对话高级参数」中把「最大生成长度」调小（例如 4096）后重试。",
        lambda ctx: (ctx.status_code is None or ctx.status_code in (400, 422))
        and _has(ctx, _MAX_TOKENS_TOO_LARGE_MARKERS),
        status_code=400,
    ),
    _MatchRule(
        "CONTEXT_LENGTH_EXCEEDED",
        "对话上下文超出模型最大限制",
        "对话上下文超出当前模型的长度限制。请在「角色与会话 → 对话高级参数」中调小「携带上下文条数」，或点舞台左上角「会话」后点击「新建会话」开启新对话。",
        lambda ctx: _has(ctx, _CONTEXT_LENGTH_MARKERS)
        or ("上下文" in ctx.raw_lower and _has(ctx, _CONTEXT_ZH_LIMIT_MARKERS)),
        status_code=400,
    ),
    _MatchRule(
        "CONTENT_FILTERED",
        "消息被服务商的内容安全审核拦下",
        "这条消息或之前的对话触发了模型服务商的内容审核，与密钥、地址和模型设置无关。可以换个说法重新发送，或切换其他模型。",
        lambda ctx: _has(ctx, _CONTENT_REJECTED_MARKERS),
    ),
    lambda ctx: diagnose_qwen_quota(ctx.raw_lower, ctx.status_code),
    _MatchRule(
        "QUOTA_EXCEEDED",
        "账户可用余额不足",
        "当前提供商账户可用余额或额度已耗尽。请前往对应模型服务商控制台充值或检查账单。",
        lambda ctx: ctx.status_code == 402
        or (ctx.status_code != 429 and (is_out_of_balance(ctx.raw_lower) or _has(ctx, _LOW_CREDIT_MARKERS))),
        status_code=402,
    ),
    lambda ctx: diagnose_provider_specific(ctx.provider_id, ctx.raw_lower, ctx.status_code),
    _MatchRule(
        "AUTH_FAILED",
        "密钥不被接受。请到申请密钥的网站重新复制。",
        "身份验证失败。请检查填写的 API Key 是否完整无误，或在提供商控制台重新生成有效密钥。",
        lambda ctx: ctx.status_code == 401 or _has(ctx, ("unauthorized", "invalid key")),
        status_code=401,
        override_status=True,
    ),
    _MatchRule(
        "FORBIDDEN",
        "访问权限受限",
        "当前账户无权访问该资源或受到网络地区策略限制。请检查网络代理环境及提供商控制台权限设置。",
        lambda ctx: ctx.status_code == 403 or "forbidden" in ctx.raw_lower,
        status_code=403,
        override_status=True,
    ),
    _diagnose_generic_rate_limit,
    # A bare 500 comes after body-based checks: servers also use it for full context or empty balance.
    _MatchRule(
        "SERVER_OVERLOADED",
        "模型服务临时故障",
        "模型服务商服务器出现临时故障，请稍后重试。通常无需修改配置。",
        lambda ctx: ctx.status_code == 500 or (ctx.status_code is None and "internal server error" in ctx.raw_lower),
        status_code=500,
        override_status=True,
    ),
)


def _format_exception_chain(exc_or_msg: Exception | str | None, exc_chain: tuple[BaseException, ...]) -> str:
    parts: list[str] = []
    for exc in exc_chain:
        name = type(exc).__name__
        text = str(exc).strip()
        parts.append(f"{name}: {text}" if text else name)
        try:
            req = getattr(exc, "request", None)
            if req is not None and getattr(req, "url", None) is not None:
                parts.append(str(req.url))
        except Exception:
            pass
    if not exc_chain and exc_or_msg:
        parts.append(str(exc_or_msg))
    return " | ".join(parts)


def _status_code_from_chain(exc_chain: tuple[BaseException, ...]) -> int | None:
    for exc in exc_chain:
        code = getattr(exc, "status_code", None)
        if code is None:
            resp = getattr(exc, "response", None)
            code = getattr(resp, "status_code", None) if resp is not None else None
        if isinstance(code, int) and 100 <= code <= 599:
            return code
    return None


def diagnose_llm_error(
    exc_or_msg: Exception | str | None = None,
    provider_id: str | None = None,
    status_code: int | None = None,
    raw_body: str | None = None,
    api_key_configured: bool | None = None,
) -> DiagnosticResult:
    """
    Inspects exceptions, status codes, and provider context to produce
    a comprehensive DiagnosticResult with actionable Chinese guidance.
    `api_key_configured=False` turns authentication failures into a missing-key hint.
    """
    exc_chain = tuple(_unwrap_exception_chain(exc_or_msg)) if isinstance(exc_or_msg, BaseException) else ()
    raw_combined = f"{_format_exception_chain(exc_or_msg, exc_chain)} {raw_body or ''}".strip()
    raw_lower = raw_combined.lower()
    sanitized_raw = MaskingFilter.sanitize(_clean_html_text(raw_combined))[:300] if raw_combined else ""

    if any(isinstance(e, WebpageEndpointError) for e in exc_chain) or WEBPAGE_ENDPOINT_SUMMARY_ZH in raw_combined:
        return DiagnosticResult(
            error_code="INVALID_BASE_URL",
            message=WEBPAGE_ENDPOINT_SUMMARY_ZH,
            guidance=WEBPAGE_ENDPOINT_ACTION_ZH,
            status_code=200,
            raw_error=sanitized_raw,
        )

    resolved_status = _extract_status_code(
        status_code if status_code is not None else _status_code_from_chain(exc_chain),
        raw_lower,
    )
    ctx = _ErrorContext(
        provider_id=(provider_id or "").strip().lower(),
        raw_lower=raw_lower,
        status_code=resolved_status,
        exc_chain=exc_chain,
        exc_types=tuple(type(e).__name__.lower() for e in exc_chain),
        api_key_configured=api_key_configured,
    )

    match = next((m for rule in _DIAGNOSTIC_PIPELINE if (m := rule(ctx)) is not None), None) or DiagnosticMatch(
        "PROVIDER_ERROR",
        "模型服务返回异常",
        "请打开「设置中心 → 对话模型」检查「接口地址」「API 密钥」与「模型名称」是否正确，或稍后重试。",
        ctx.status_code,
    )
    return DiagnosticResult(
        error_code=match.error_code,
        message=match.message,
        guidance=match.guidance,
        status_code=match.status_code,
        raw_error=sanitized_raw,
    )
