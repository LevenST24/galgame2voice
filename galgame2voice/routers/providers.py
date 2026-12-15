"""
Provider and Connectivity Testing Router for galgame2voice.
Provides REST endpoints for LLM/STT provider configurations
and in-flight connectivity testing.
"""

import logging
import sqlite3
from typing import Any

import aiosqlite
from fastapi import APIRouter, HTTPException, status

from galgame2voice.adapters.base import clean_api_key, clean_base_url, clean_model_name, has_invalid_api_key_chars
from galgame2voice.adapters.registry import (
    get_llm_adapter as get_llm_adapter,
    get_provider_preset,
    list_builtin_provider_presets,
    list_provider_presets,
)
from galgame2voice.database import crud
from galgame2voice.database.crud import is_masked_key
from galgame2voice.database.crud_modules.providers import same_url_origin
from galgame2voice.database.models import (
    ProviderCreate,
    ProviderUpdate,
)
from galgame2voice.database.session import get_db
from galgame2voice.routers.provider_testing import (
    _INVALID_API_KEY_DETAIL,
    ProviderTestRequest as ProviderTestRequest,
    ProviderTestResponse as ProviderTestResponse,
    _allow_private_endpoints as _allow_private_endpoints,
    _enforce_llm_url_guard,
    _preflight_bad_request_response as _preflight_bad_request_response,
    _resolve_provider_preset_defaults as _resolve_provider_preset_defaults,
    _resolve_provider_test_credentials as _resolve_provider_test_credentials,
    run_provider_test,
)
from galgame2voice.utils.logger import describe_database_write_error, sanitize_error_detail

logger = logging.getLogger("galgame2voice.routers.providers")
router = APIRouter(tags=["Providers & Testing"])


# ============================================================================
# Provider Management Endpoints
# ============================================================================

@router.get(
    "/providers",
    summary="List Configured Providers",
    description="Returns all configured LLM/STT providers (with masked keys) and available presets.",
)
async def list_providers():
    async with get_db() as conn:
        providers = await crud.list_providers(conn, mask=True)
        presets = list_provider_presets()
        builtin_presets = list_builtin_provider_presets()
        existing_ids = {p.id for p in providers}
        all_providers = [p.model_dump() for p in providers]
        for pr in presets:
            if pr["id"] not in existing_ids:
                all_providers.append({
                    "id": pr["id"],
                    "name": pr.get("name", pr["id"]),
                    "api_base_url": pr.get("default_base_url", ""),
                    "chat_model": pr.get("default_chat_model", ""),
                    "stt_model": pr.get("default_stt_model", ""),
                    "api_key": "",
                    "api_key_unreadable": False,
                    "is_active": False,
                    "custom_headers": {},
                    "reasoning_effort": pr.get("default_reasoning_effort"),
                })
        return {
            "providers": all_providers,
            "presets": presets,
            "builtin_presets": builtin_presets,
        }


@router.get(
    "/providers/{provider_id}",
    summary="Get Single Provider",
    description="Returns provider details by ID with masked API key.",
)
async def get_provider(provider_id: str):
    clean_id = (provider_id or "").strip().lower()
    if not clean_id or len(clean_id) > 64:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Provider '{provider_id}' not found")
    async with get_db() as conn:
        provider = await crud.get_provider(conn, clean_id, mask=True)
        if not provider:
            preset = get_provider_preset(clean_id)
            if preset:
                return {
                    "provider": {
                        "id": clean_id,
                        "name": preset.get("name", clean_id),
                        "api_base_url": preset.get("default_base_url", ""),
                        "chat_model": preset.get("default_chat_model", ""),
                        "stt_model": preset.get("default_stt_model", ""),
                        "api_key": "",
                        "api_key_unreadable": False,
                        "is_active": False,
                        "custom_headers": {},
                        "reasoning_effort": preset.get("default_reasoning_effort"),
                    }
                }
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Provider '{provider_id}' not found")
        return {"provider": provider.model_dump()}


async def _update_existing_provider(
    conn: Any, provider_id: str, provider_data: dict[str, Any], existing: Any
) -> dict[str, Any]:
    """Updates an existing LLM provider configuration with validation."""
    update_kwargs: dict[str, Any] = {}
    if "name" in provider_data and provider_data["name"] is not None:
        update_kwargs["name"] = provider_data["name"]
    if "api_base_url" in provider_data or "base_url" in provider_data:
        url_val = provider_data.get("api_base_url") or provider_data.get("base_url")
        if url_val is not None:
            url_val = clean_base_url(url_val)
            await _enforce_llm_url_guard(url_val)
            update_kwargs["api_base_url"] = url_val
    if "api_key" in provider_data and provider_data["api_key"] is not None:
        cleaned_key = clean_api_key(provider_data["api_key"])
        if has_invalid_api_key_chars(cleaned_key):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_INVALID_API_KEY_DETAIL)
        update_kwargs["api_key"] = cleaned_key
    if "chat_model" in provider_data or "model" in provider_data:
        model_val = provider_data.get("chat_model") or provider_data.get("model")
        if model_val is not None:
            update_kwargs["chat_model"] = clean_model_name(model_val)
    if "stt_model" in provider_data and provider_data["stt_model"] is not None:
        update_kwargs["stt_model"] = provider_data["stt_model"]
    if "is_active" in provider_data and provider_data["is_active"] is not None:
        update_kwargs["is_active"] = provider_data["is_active"]
    if "custom_headers" in provider_data and provider_data["custom_headers"] is not None:
        update_kwargs["custom_headers"] = provider_data["custom_headers"]
    if "reasoning_effort" in provider_data:
        update_kwargs["reasoning_effort"] = provider_data["reasoning_effort"]

    new_url, new_key = update_kwargs.get("api_base_url"), str(update_kwargs.get("api_key") or "").strip()
    if (provider_id != "custom" and existing.api_key and new_url and existing.api_base_url
            and (not new_key or is_masked_key(new_key)) and not same_url_origin(new_url, existing.api_base_url)):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="更换「接口地址」时，请在「API 密钥」处重新填入完整密钥，避免将已保存的原服务商密钥发往新地址。")

    try:
        updates = ProviderUpdate(**update_kwargs)
        updated = await crud.update_provider(conn, provider_id, updates)
        return {"status": "success", "provider": updated.model_dump() if updated else None}
    except Exception as exc:
        if describe_database_write_error(exc):
            raise
        safe_err = sanitize_error_detail(exc)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid provider parameters: {safe_err}",
        ) from exc


async def _create_new_provider(
    conn: Any, provider_id: str, provider_data: dict[str, Any]
) -> dict[str, Any]:
    """Creates a new LLM provider record populated with preset defaults."""
    preset = get_provider_preset(provider_id)
    name = provider_data.get("name") or (preset["name"] if preset else provider_id.capitalize())
    user_supplied_url = clean_base_url(provider_data.get("api_base_url") or provider_data.get("base_url"))
    if user_supplied_url:
        await _enforce_llm_url_guard(user_supplied_url)
    base_url = (
        user_supplied_url
        or (preset["default_base_url"] if preset else "https://api.openai.com/v1")
    )
    chat_model = (
        clean_model_name(provider_data.get("chat_model") or provider_data.get("model"))
        or (preset or get_provider_preset("openai"))["default_chat_model"]
    )
    stt_model = (
        provider_data.get("stt_model")
        or (preset["default_stt_model"] if preset else "")
    )
    is_active = bool(provider_data.get("is_active", False))
    api_key = clean_api_key(provider_data.get("api_key", ""))
    if has_invalid_api_key_chars(api_key):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=_INVALID_API_KEY_DETAIL)
    if is_masked_key(api_key):
        api_key = ""
    custom_headers = provider_data.get("custom_headers") or {}
    reasoning_effort = provider_data.get("reasoning_effort")
    if "reasoning_effort" not in provider_data and preset:
        reasoning_effort = preset.get("default_reasoning_effort")

    try:
        new_provider = ProviderCreate(
            id=provider_id,
            name=name,
            api_base_url=base_url,
            api_key=api_key,
            chat_model=chat_model,
            stt_model=stt_model,
            is_active=is_active,
            custom_headers=custom_headers,
            reasoning_effort=reasoning_effort,
        )
        created = await crud.create_provider(conn, new_provider)
        return {"status": "created", "provider": created.model_dump()}
    except Exception as exc:
        if describe_database_write_error(exc):
            raise
        safe_err = sanitize_error_detail(exc)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid provider creation parameters: {safe_err}",
        ) from exc


@router.post(
    "/providers",
    summary="Create or Update Provider",
    description="Upserts an LLM/STT provider profile, safely retaining existing secret keys if masked.",
)
async def create_or_update_provider(provider_data: dict[str, Any]):
    raw_id = provider_data.get("id") or provider_data.get("provider_type")
    if not raw_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Missing required field 'id' or 'provider_type'",
        )

    provider_id = str(raw_id).strip().lower()
    if not provider_id or len(provider_id) > 64:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Provider identifier must be between 1 and 64 characters",
        )

    async with get_db() as conn:
        existing = await crud.get_provider_raw(conn, provider_id)
        if existing:
            return await _update_existing_provider(conn, provider_id, provider_data, existing)
        return await _create_new_provider(conn, provider_id, provider_data)


@router.put(
    "/providers/{provider_id}",
    summary="Update Provider",
    description="Updates an existing provider configuration by ID.",
)
async def update_provider(provider_id: str, provider_data: dict[str, Any]):
    data = dict(provider_data)
    data["id"] = provider_id
    return await create_or_update_provider(data)


@router.delete(
    "/providers/{provider_id}",
    summary="Delete Provider",
    description="Deletes a provider configuration by ID.",
)
async def delete_provider(provider_id: str):
    clean_id = (provider_id or "").strip().lower()
    if not clean_id or len(clean_id) > 64:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Provider '{provider_id}' not found")
    async with get_db() as conn:
        success = await crud.delete_provider(conn, clean_id)
        if not success:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Provider '{provider_id}' not found")
        return {"status": "deleted", "provider_id": clean_id}


@router.delete(
    "/providers/{provider_id}/api_key",
    summary="Clear Provider API Key",
    description="Removes the saved API key of a provider and keeps its other settings.",
)
async def clear_provider_api_key(provider_id: str):
    clean_id = (provider_id or "").strip().lower()
    if not clean_id or len(clean_id) > 64:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Provider '{provider_id}' not found")
    async with get_db() as conn:
        if not await crud.clear_provider_api_key(conn, clean_id):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Provider '{provider_id}' not found")
        provider = await crud.get_provider(conn, clean_id, mask=True)
        return {"status": "cleared", "provider": provider.model_dump() if provider else None}


@router.post(
    "/providers/{provider_id}/activate",
    summary="Set Active Provider",
    description="Sets specified provider as the active LLM provider.",
)
async def activate_provider(provider_id: str):
    clean_id = (provider_id or "").strip().lower()
    if not clean_id or len(clean_id) > 64:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Provider ID must be between 1 and 64 characters")
    async with get_db() as conn:
        existing = await crud.get_provider_raw(conn, clean_id)
        if not existing:
            preset = get_provider_preset(clean_id)
            if preset:
                new_provider = ProviderCreate(
                    id=clean_id,
                    name=preset["name"],
                    api_base_url=preset["default_base_url"],
                    api_key="",
                    chat_model=preset["default_chat_model"],
                    stt_model=preset["default_stt_model"],
                    is_active=True,
                    reasoning_effort=preset.get("default_reasoning_effort"),
                )
                try:
                    await crud.create_provider(conn, new_provider)
                except (sqlite3.IntegrityError, aiosqlite.IntegrityError):
                    # Concurrently created by parallel activation request (TOCTOU safe)
                    pass
                except Exception as exc:
                    if describe_database_write_error(exc):
                        raise
                    logger.debug("Non-critical: error while creating preset provider: %s", exc)
        success = await crud.set_active_provider(conn, clean_id)
        if not success:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Provider '{provider_id}' not found")
        active = await crud.get_active_provider(conn, mask=True)
        return {"status": "success", "active_provider": active.model_dump() if active else None}


@router.post(
    "/providers/test",
    response_model=ProviderTestResponse,
    summary="Test Provider Connectivity",
    description="Probes connection, verifies credentials, measures latency, and discovers available models.",
)
async def test_provider(req: ProviderTestRequest):
    return await run_provider_test(req, get_llm_adapter_fn=get_llm_adapter)
