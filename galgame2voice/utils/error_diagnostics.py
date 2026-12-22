"""
Structured Error Diagnostics & User Guidance for galgame2voice.
Intercepts provider HTTP errors, authentication failures, and network transport faults,
translating them into user-friendly Chinese diagnostic recommendations.
"""

from __future__ import annotations

from dataclasses import replace
import math
import re
from typing import Any

from galgame2voice.utils.error_rules import (
    _DIAGNOSTIC_PIPELINE,
    _ErrorContext,
    _clean_html_text as _clean_html_text,
    _extract_status_code as _extract_status_code,
)
from galgame2voice.utils.error_types import (
    CONTENT_FILTER_FINISH_REASONS as CONTENT_FILTER_FINISH_REASONS,
    EMPTY_REPLY_CONTENT_FILTERED as EMPTY_REPLY_CONTENT_FILTERED,
    EMPTY_REPLY_DEFAULT as EMPTY_REPLY_DEFAULT,
    EMPTY_REPLY_STOPPED_ON_LENGTH as EMPTY_REPLY_STOPPED_ON_LENGTH,
    EMPTY_REPLY_UNREADABLE as EMPTY_REPLY_UNREADABLE,
    RETRYABLE_DIAGNOSTIC_CODES as RETRYABLE_DIAGNOSTIC_CODES,
    STREAM_TRUNCATED_CONTENT_FILTERED as STREAM_TRUNCATED_CONTENT_FILTERED,
    STREAM_TRUNCATED_ON_LENGTH as STREAM_TRUNCATED_ON_LENGTH,
    WEBPAGE_ENDPOINT_ACTION_ZH as WEBPAGE_ENDPOINT_ACTION_ZH,
    WEBPAGE_ENDPOINT_SUMMARY_ZH as WEBPAGE_ENDPOINT_SUMMARY_ZH,
    ConfigurationSelectionError as ConfigurationSelectionError,
    DiagnosticResult as DiagnosticResult,
    EmptyReplyError as EmptyReplyError,
    RateLimitedError as RateLimitedError,
    StreamIncompleteError as StreamIncompleteError,
    StreamTruncatedError as StreamTruncatedError,
    WebpageEndpointError as WebpageEndpointError,
    _CONFIGURATION_SELECTION_GUIDANCE,
    is_retryable_diagnostic_code as is_retryable_diagnostic_code,
    normalize_diagnostic_code as normalize_diagnostic_code,
)
from galgame2voice.utils.http_client import environment_proxy_for, is_local_or_lan_url
from galgame2voice.utils.logger import MaskingFilter
from galgame2voice.utils.provider_diagnostics import (
    DiagnosticMatch,
    is_out_of_balance as is_out_of_balance,
    retry_delay_from_body as retry_delay_from_body,
)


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
