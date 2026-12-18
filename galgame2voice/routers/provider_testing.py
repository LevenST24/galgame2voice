"""
Provider connectivity testing schemas and probe helpers for galgame2voice.
"""

import asyncio
import logging
from typing import Any, Literal

from fastapi import HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from galgame2voice.adapters.base import clean_api_key, clean_base_url, clean_model_name, has_invalid_api_key_chars
from galgame2voice.adapters.registry import get_llm_adapter, get_provider_preset
from galgame2voice.database import crud
from galgame2voice.database.crud_modules.providers import same_url_origin
from galgame2voice.database.session import get_db
from galgame2voice.security import url_guard
from galgame2voice.utils.error_diagnostics import (
    format_provider_error,
    is_retryable_diagnostic_code,
    normalize_diagnostic_code,
)

logger = logging.getLogger("galgame2voice.routers.providers")
_INVALID_API_KEY_DETAIL = "API 密钥包含中文或无效字符，请删掉多余的中文说明或全角标点，只粘贴英文和数字密钥后点「保存并启用此模型」。"


async def _allow_private_endpoints() -> bool:
    async with get_db() as conn:
        settings = await crud.get_settings_raw(conn)
    return bool(getattr(settings, "allow_private_llm_endpoints", False))


async def _enforce_llm_url_guard(base_url: str | None) -> bool:
    """Rejects LLM provider base URLs that resolve to loopback/private ranges
    unless the operator explicitly enabled private endpoints."""
    if not base_url:
        return False
    allow_private = await _allow_private_endpoints()
    ok, reason = await asyncio.to_thread(url_guard.validate_llm_base_url, base_url, allow_private)
    if not ok:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=reason)
    return allow_private


class ProviderTestRequest(BaseModel):
    """Payload for real-time provider connectivity and credential testing."""
    provider_type: str | None = None
    id: str | None = None
    api_key: str | None = None
    base_url: str | None = None
    api_base_url: str | None = None
    model: str | None = None
    chat_model: str | None = None
    custom_headers: dict[str, Any] | None = None
    reasoning_effort: Literal["none", "low", "medium", "high"] | None = None


class ProviderTestResponse(BaseModel):
    """Response of provider connectivity and latency test."""
    __test__ = False
    success: bool
    message: str
    latency_ms: float | None = None
    models: list[str] | None = None
    error_code: str | None = None
    error_title: str | None = None
    diagnostic: str | None = None
    status_code: int | None = None
    error: str | None = None
    diagnostic_code: str | None = None
    summary_zh: str | None = None
    action_zh: str | None = None
    retryable: bool | None = None


async def _resolve_provider_test_credentials(
    provider_id: str,
    api_key: str,
    base_url: str | None,
) -> tuple[str, str | None, bool]:
    """Resolves unmasked API key and base URL from database; the SSRF guard runs in the caller."""
    key_unreadable = False
    if not api_key or "****" in api_key:
        async with get_db() as conn:
            stored = await crud.get_provider_raw(conn, provider_id)
            if stored and (stored.api_key or stored.api_key_unreadable):
                # Credential leak guard: stored keys may only be sent to the base_url origin they were saved with
                if base_url and stored.api_base_url and not same_url_origin(base_url, stored.api_base_url):
                    if provider_id == "custom":
                        # Custom endpoints need no key (Ollama, LM Studio): test the new
                        # address without the stored one instead of refusing.
                        return "", base_url, False
                    if stored.api_key:
                        raise HTTPException(
                            status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Cannot test custom base_url with stored API key. Please provide the explicit API key."
                        )
                api_key = stored.api_key
                key_unreadable = bool(stored.api_key_unreadable and not stored.api_key)
                if not base_url:
                    base_url = clean_base_url(stored.api_base_url) or None
    return api_key, base_url, key_unreadable


def _resolve_provider_preset_defaults(
    provider_id: str,
    model: str | None,
    base_url: str | None,
) -> tuple[str | None, str | None]:
    """Fills missing model or base_url from predefined provider presets."""
    if not model or not base_url:
        preset = get_provider_preset(provider_id)
        if preset:
            if not model:
                model = preset.get("default_chat_model")
            if not base_url:
                base_url = preset.get("default_base_url")
    return model, base_url


def _preflight_bad_request_response(
    *,
    detail: str,
    diagnostic_code: str,
    summary_zh: str,
    action_zh: str,
) -> JSONResponse:
    """Builds a structured HTTP 400 response for preflight provider test rejections while preserving `detail`."""
    return JSONResponse(
        status_code=status.HTTP_400_BAD_REQUEST,
        content={
            "detail": detail,
            "success": False,
            "message": detail,
            "latency_ms": 0.0,
            "models": [],
            "error_code": diagnostic_code,
            "error_title": summary_zh,
            "diagnostic": action_zh,
            "status_code": 400,
            "error": summary_zh,
            "diagnostic_code": diagnostic_code,
            "summary_zh": summary_zh,
            "action_zh": action_zh,
            "retryable": False,
        },
    )


async def run_provider_test(
    req: ProviderTestRequest,
    get_llm_adapter_fn: Any = get_llm_adapter,
) -> ProviderTestResponse | JSONResponse:
    """Executes preflight checks and connectivity probe for a provider test request."""
    provider_id = (req.provider_type or req.id or "openai").strip().lower()
    api_key = req.api_key or ""
    base_url = clean_base_url(req.base_url or req.api_base_url) or None
    model = clean_model_name(req.model or req.chat_model) or None
    custom_headers = req.custom_headers or {}
    reasoning_effort = req.reasoning_effort
    if "reasoning_effort" not in req.model_fields_set:
        async with get_db() as conn:
            stored = await crud.get_provider_raw(conn, provider_id)
            if stored:
                reasoning_effort = stored.reasoning_effort

    try:
        api_key, base_url, key_unreadable = await _resolve_provider_test_credentials(provider_id, api_key, base_url)
    except HTTPException as exc:
        return _preflight_bad_request_response(
            detail=str(exc.detail),
            diagnostic_code="CREDENTIAL_HOST_MISMATCH",
            summary_zh="已保存密钥不能直接发往新的接口地址",
            action_zh="更换「接口地址」测试时，请在「API 密钥」处重新填入完整密钥，避免将已保存的原服务商密钥发往新地址。",
        )

    model, base_url = _resolve_provider_preset_defaults(provider_id, model, base_url)

    # SSRF guard: the effective base_url (explicit or stored) must pass the
    # private-network check before any credentials are attached to the request.
    try:
        allow_private = await _enforce_llm_url_guard(base_url)
    except HTTPException as exc:
        detail_str = str(exc.detail)
        if "允许连接本机或局域网的模型服务" in detail_str or "允许私网 LLM 端点" in detail_str:
            return _preflight_bad_request_response(
                detail=detail_str,
                diagnostic_code="PRIVATE_ENDPOINT_BLOCKED",
                summary_zh="私网或本机模型地址未启用",
                action_zh=(
                    "如确需连接本机或局域网模型服务（如 Ollama、vLLM、LM Studio），"
                    "或正在使用代理软件的 TUN 模式，请在「设置中心 → 对话模型」勾选「允许连接本机或局域网的模型服务」后重试；"
                    "否则请改用公网 HTTPS 接口地址。"
                ),
            )
        return _preflight_bad_request_response(
            detail=detail_str,
            diagnostic_code="INVALID_BASE_URL",
            summary_zh="接口地址格式或协议无效",
            action_zh=f"{detail_str}。请在「设置中心 → 对话模型」检查「接口地址」配置，填写合法的 http:// 或 https:// 接口地址后重试。",
        )

    if key_unreadable and provider_id != "custom":
        # Custom endpoints may need no key at all (Ollama), so their test still goes out without it.
        return _preflight_bad_request_response(
            detail="之前保存的 API 密钥在这台电脑上读不出来，请重新填写后再测试。",
            diagnostic_code="API_KEY_MISSING",
            summary_zh="之前保存的 API 密钥无法读取",
            action_zh=(
                "密钥按 Windows 账户加密保存，换电脑、重装系统或换账户后读不出来。"
                "请在「设置中心 → 对话模型」重新填入完整 API 密钥，再测试或保存。"
            ),
        )

    api_key = clean_api_key(api_key)
    if has_invalid_api_key_chars(api_key):
        return _preflight_bad_request_response(
            detail=_INVALID_API_KEY_DETAIL,
            diagnostic_code="AUTH_INVALID_KEY",
            summary_zh="API 密钥包含中文或无效字符",
            action_zh="API 密钥只能包含英文、数字和常见英文符号。请在「设置中心 → 对话模型」删掉密钥里的中文或全角字符，重新完整粘贴后再测试。",
        )

    adapter = get_llm_adapter_fn(
        provider_id_or_config=provider_id,
        api_key=api_key,
        base_url=base_url,
        custom_headers=custom_headers,
        allow_private=allow_private,
        reasoning_effort=reasoning_effort,
    )

    try:
        result = await adapter.test_connection(model=model)
        if not result.success:
            diag_info: dict[str, Any] = {}
            if not (result.error_code and result.error and result.diagnostic):
                diag_info = format_provider_error(
                    provider_id=provider_id,
                    status_code=result.status_code,
                    raw_error=result.error or result.message,
                    api_key_configured=getattr(adapter, "api_key_configured", bool(clean_api_key(getattr(adapter, "api_key", "")))),
                )
            error_code = result.error_code or diag_info.get("error_code")
            error_title = (result.error if result.error_code else None) or diag_info.get("error") or "连通性测试未通过"
            diagnostic = result.diagnostic or diag_info.get("diagnostic") or result.message
            status_code = result.status_code if result.status_code is not None else diag_info.get("status_code")
            diagnostic_code = normalize_diagnostic_code(error_code)
            return ProviderTestResponse(
                success=False,
                message=result.message,
                latency_ms=result.latency_ms,
                models=result.models,
                error_code=error_code,
                error_title=error_title,
                diagnostic=diagnostic,
                status_code=status_code,
                error=error_title,
                diagnostic_code=diagnostic_code,
                summary_zh=error_title,
                action_zh=diagnostic,
                retryable=is_retryable_diagnostic_code(diagnostic_code),
            )
        return ProviderTestResponse(
            success=result.success,
            message=result.message,
            latency_ms=result.latency_ms,
            models=result.models,
        )
    except Exception as exc:
        logger.error("Provider test failed for '%s': %s", provider_id, exc, exc_info=True)
        diag_info = format_provider_error(
            provider_id=provider_id,
            status_code=getattr(exc, "status_code", None),
            raw_error=exc,
            api_key_configured=getattr(adapter, "api_key_configured", bool(clean_api_key(getattr(adapter, "api_key", "")))),
        )
        return ProviderTestResponse(
            success=False,
            message=diag_info["error"],
            latency_ms=0.0,
            models=[],
            error_code=diag_info["error_code"],
            error_title=diag_info["error"],
            diagnostic=diag_info["diagnostic"],
            status_code=diag_info["status_code"],
            error=diag_info["error"],
            diagnostic_code=diag_info["diagnostic_code"],
            summary_zh=diag_info["summary_zh"],
            action_zh=diag_info["action_zh"],
            retryable=diag_info["retryable"],
        )
