"""
Leaf provider metadata and provider-specific diagnostic rules for galgame2voice.

This module intentionally stays free of ``galgame2voice.adapters`` imports so
``galgame2voice.utils`` never forms a circular dependency with the adapter layer.
"""

from __future__ import annotations

import math
from typing import Callable

from .provider_presets import (
    BUILTIN_PROVIDER_METADATA,
    DiagnosticMatch,
    _QWEN_TPM_LIMIT_MARKER,
    _host_matches,
    extract_url_hostname,
    get_provider_default_chat_model,
    get_provider_display_name,
    is_out_of_balance,
    resolve_preset_default_model_by_url,
    retry_delay_from_body,
)

__all__ = [
    "BUILTIN_PROVIDER_METADATA",
    "DiagnosticMatch",
    "_host_matches",
    "diagnose_anthropic",
    "diagnose_gemini",
    "diagnose_openai",
    "diagnose_provider_specific",
    "diagnose_qwen_quota",
    "diagnose_xai",
    "extract_url_hostname",
    "get_provider_default_chat_model",
    "get_provider_display_name",
    "is_out_of_balance",
    "resolve_preset_default_model_by_url",
    "retry_delay_from_body",
]


_GEMINI_429_MARKERS: tuple[str, ...] = (
    "quota exceeded for metric",
    "resource_exhausted",
    "google.rpc.quotafailure",
    "ai.google.dev/gemini-api/docs/rate-limits",
)
_GEMINI_PERMISSION_MARKERS: tuple[str, ...] = (
    "permission_denied",
    "has not been used in project",
    "api is disabled",
)
_GEMINI_REGION_MARKERS: tuple[str, ...] = (
    "location is not supported",
    "failed_precondition",
    "region",
)
_GEMINI_AUTH_EXPLICIT: tuple[str, ...] = (
    "api key not valid",
    "please pass a valid api key",
    "api_key_invalid",
    "invalid api key",
)
_GEMINI_AUTH_AMBIGUOUS: tuple[str, ...] = ("api key", "api_key")
_XAI_AUTH_EXPLICIT: tuple[str, ...] = ("incorrect api key", "invalid api key", "invalid_api_key")
_OPENAI_AUTH_EXPLICIT: tuple[str, ...] = ("invalid_api_key", "incorrect api key")
_STANDARD_AUTH_AMBIGUOUS: tuple[str, ...] = ("api key", "api_key", "unauthorized")
_QWEN_FREE_TIER_MARKERS: tuple[str, ...] = (
    "freetieronly",
    "free tier of the model has been exhausted",
    "free allocated quota exceeded",
)


def _contains_any(text: str, markers: tuple[str, ...]) -> bool:
    return any(marker in text for marker in markers)


def _matches_auth_failure(
    raw_lower: str,
    status_code: int | None,
    *,
    explicit_phrases: tuple[str, ...],
    ambiguous_phrases: tuple[str, ...] = (),
) -> bool:
    return (
        status_code == 401
        or _contains_any(raw_lower, explicit_phrases)
        or (
            bool(ambiguous_phrases)
            and status_code in (400, None)
            and _contains_any(raw_lower, ambiguous_phrases)
        )
    )


def diagnose_gemini(raw_lower: str, status_code: int | None) -> DiagnosticMatch | None:
    """Provider-specific diagnostics for Google Gemini endpoints."""
    # Gemini words its per-minute and per-day request limits as "You exceeded your current quota"
    # or "Resource has been exhausted"; the money is fine, and the quotaId says which limit it was.
    if (status_code == 429 and _contains_any(raw_lower, _GEMINI_429_MARKERS)) or "resource_exhausted" in raw_lower:
        if "perday" in raw_lower:
            return DiagnosticMatch(
                error_code="GEMINI_DAILY_LIMIT",
                message="Gemini 今天的请求次数已用完",
                guidance=(
                    "Google 给这个密钥的每日请求次数已用完（免费密钥通常每天几十到几百次），北京时间下午 3~4 点重置。"
                    "可以等重置后再试，或在「设置中心 → 对话模型」换用其他模型（每个模型的次数分开计算）。"
                ),
                status_code=429,
            )
        wait_s = retry_delay_from_body(raw_lower)
        wait = (
            f"请约 {math.ceil(wait_s)} 秒后重试（每分钟上限约一分钟内恢复）"
            if wait_s
            else "请稍候重试（通常等一分钟左右即可恢复）"
        )
        return DiagnosticMatch(
            error_code="GEMINI_RATE_LIMIT",
            message="Gemini 请求太频繁",
            guidance=f"Google 限制了这个密钥每分钟的请求次数和字数，免费密钥的上限较低。{wait}；如果一直出现，可能是今天的请求次数也已用完。",
            status_code=429,
        )

    if _contains_any(raw_lower, _GEMINI_PERMISSION_MARKERS):
        return DiagnosticMatch(
            error_code="GEMINI_PERMISSION_DENIED",
            message="Google Cloud API 权限未开通",
            guidance="当前 Google 账户未启用 Generative Language API 权限，请登录 Google Cloud 控制台开通相应服务权限并绑定结算账号。",
            status_code=403,
        )

    if status_code == 403 or _contains_any(raw_lower, _GEMINI_REGION_MARKERS):
        return DiagnosticMatch(
            error_code="GEMINI_REGION_RESTRICTED",
            message="Google Gemini 地区访问受限",
            guidance=(
                "当前网络环境所在地区暂不受 Google Gemini 官方支持。"
                "请开启支持地区的海外网络代理（如美区、日区、新加坡节点），"
                "或在「设置中心 → 对话模型」将「接口地址」改为可用的第三方中转代理地址。"
            ),
            status_code=403,
        )

    if _matches_auth_failure(
        raw_lower,
        status_code,
        explicit_phrases=_GEMINI_AUTH_EXPLICIT,
        ambiguous_phrases=_GEMINI_AUTH_AMBIGUOUS,
    ):
        return DiagnosticMatch(
            error_code="GEMINI_KEY_INVALID",
            message="Google Gemini API Key 无效或格式错误",
            guidance="Gemini 密钥验证失败。建议前往 Google AI Studio (https://aistudio.google.com/) 重新申领有效的 API Key（通常以 AIzaSy 开头）。",
            status_code=status_code or 400,
        )
    return None


def diagnose_xai(raw_lower: str, status_code: int | None) -> DiagnosticMatch | None:
    """Provider-specific diagnostics for xAI (Grok) endpoints."""
    if _matches_auth_failure(
        raw_lower,
        status_code,
        explicit_phrases=_XAI_AUTH_EXPLICIT,
        ambiguous_phrases=_STANDARD_AUTH_AMBIGUOUS,
    ):
        return DiagnosticMatch(
            error_code="XAI_AUTH_FAILED",
            message="xAI (Grok) 身份验证失败",
            guidance="xAI API Key 鉴权失败，请检查密钥或在 console.x.ai 确认账户状态与额度，并确认已开通 Grok 模型使用权限。",
            status_code=401,
        )

    if status_code == 403 or "forbidden" in raw_lower:
        return DiagnosticMatch(
            error_code="XAI_FORBIDDEN",
            message="xAI (Grok) 访问受限",
            guidance="当前 IP 节点或账户无权调用 xAI API。请检查代理节点是否位于受支持地区，并确认账户已完成实名验证并绑定有效信用卡或积分。",
            status_code=403,
        )

    if status_code == 429:
        return DiagnosticMatch(
            error_code="XAI_QUOTA_EXCEEDED",
            message="xAI 积分不足或频次超限",
            guidance="xAI 账户积分已耗尽或请求并发超限。请前往 xAI 开发者控制台 (https://console.x.ai/) 充值积分或等待频次窗口重置后重试。",
            status_code=429,
        )
    return None


def diagnose_openai(raw_lower: str, status_code: int | None) -> DiagnosticMatch | None:
    """Provider-specific diagnostics for OpenAI endpoints."""
    if _matches_auth_failure(
        raw_lower,
        status_code,
        explicit_phrases=_OPENAI_AUTH_EXPLICIT,
        ambiguous_phrases=_STANDARD_AUTH_AMBIGUOUS,
    ):
        return DiagnosticMatch(
            error_code="OPENAI_AUTH_FAILED",
            message="OpenAI API Key 身份验证失败",
            guidance="身份验证失败。请检查输入的 sk- 密钥是否完整无误，或在 OpenAI 控制台 (https://platform.openai.com/api-keys) 重新创建密钥。",
            status_code=401,
        )

    if status_code == 429:
        if "quota" in raw_lower:
            return DiagnosticMatch(
                error_code="OPENAI_QUOTA_EXCEEDED",
                message="OpenAI 账户额度已耗尽",
                guidance="当前 OpenAI 账户可用额度为 0 或已过期。请登录 OpenAI 开发者平台 (https://platform.openai.com/account/billing) 充值或绑定支付方式。",
                status_code=429,
            )
        return DiagnosticMatch(
            error_code="OPENAI_RATE_LIMIT",
            message="OpenAI 请求频率超限",
            guidance="请求过于频繁，超出了当前账户的频率或字数限额。请稍候重试，或在「角色与会话 → 对话高级参数」中调小「最大生成长度」。",
            status_code=429,
        )
    return None


def diagnose_anthropic(raw_lower: str, status_code: int | None) -> DiagnosticMatch | None:
    """Provider-specific diagnostics for Anthropic Claude endpoints."""
    if _matches_auth_failure(raw_lower, status_code, explicit_phrases=("authentication_error",)):
        return DiagnosticMatch(
            error_code="ANTHROPIC_AUTH_FAILED",
            message="Anthropic Claude 身份验证失败",
            guidance="Anthropic API Key 错误或未生效。请登录 Anthropic 控制台 (https://console.anthropic.com/) 确认密钥并检查可用额度。",
            status_code=401,
        )
    if status_code == 429 or "rate_limit_error" in raw_lower:
        return DiagnosticMatch(
            error_code="ANTHROPIC_RATE_LIMIT",
            message="Anthropic Claude 速率超限或额度不足",
            guidance="已触发 Anthropic 账户的速率限制或账户余额耗尽，请检查控制台账单与请求限额。",
            status_code=429,
        )
    return None


def diagnose_qwen_quota(raw_lower: str, status_code: int | None) -> DiagnosticMatch | None:
    """Alibaba Cloud Model Studio (百炼) quota answers that are not an empty balance."""
    if _contains_any(raw_lower, _QWEN_FREE_TIER_MARKERS):
        return DiagnosticMatch(
            error_code="QWEN_FREE_TIER_EXHAUSTED",
            message="这个模型的免费额度已用完",
            guidance=(
                "阿里云百炼的免费额度按模型分开计算，这个模型的已经用完。"
                "可以在「设置中心 → 对话模型」换用其他模型；"
                "如果想继续付费使用这个模型，到百炼控制台的免费额度页面关闭它的「免费额度用完即停」。"
            ),
            status_code=status_code or 403,
        )
    # Throttling.AllocationQuota: the tokens-per-minute limit, worded as a quota.
    if status_code in (429, None) and _QWEN_TPM_LIMIT_MARKER in raw_lower:
        return DiagnosticMatch(
            error_code="QWEN_RATE_LIMIT",
            message="每分钟处理的字数超出上限",
            guidance=(
                "阿里云百炼限制了这个模型每分钟能处理的字数（包括带上的历史对话）。"
                "请等一分钟左右再试；如果经常出现，可以在「角色与会话 → 对话高级参数」中调小「携带上下文条数」。"
            ),
            status_code=429,
        )
    return None


_ProviderRule = Callable[[str, int | None], DiagnosticMatch | None]

_PROVIDER_DIAGNOSTIC_ROUTES: tuple[tuple[str, tuple[str, ...], _ProviderRule], ...] = (
    (
        "gemini",
        ("generativelanguage.googleapis.com", "googleapis.com", "ai.google.dev", "resource_exhausted"),
        diagnose_gemini,
    ),
    ("xai", ("api.x.ai",), diagnose_xai),
    ("openai", ("api.openai.com",), diagnose_openai),
    ("anthropic", ("api.anthropic.com",), diagnose_anthropic),
)


def diagnose_provider_specific(
    provider_id: str,
    raw_lower: str,
    status_code: int | None,
) -> DiagnosticMatch | None:
    """Runs provider-specific diagnostic rules matching either provider ID or host/body markers."""
    for route_id, markers, handler in _PROVIDER_DIAGNOSTIC_ROUTES:
        if provider_id == route_id or _contains_any(raw_lower, markers):
            match = handler(raw_lower, status_code)
            if match is not None:
                return match
    return None
