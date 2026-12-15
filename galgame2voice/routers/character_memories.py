"""Character memories and relationship routes for /api/characters/*."""

import asyncio
from typing import Any

import aiosqlite
from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, field_validator

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services.character_behavior import (
    GENERIC_DEFAULT_BEHAVIOR,
    resolve_character_behavior_with_source,
)
from galgame2voice.services.character_identity import memory_owner_id
from galgame2voice.services.chat_pipelines.context_builder import (
    _is_lookalike_voice,
    _resolve_context_voice_profile,
)
from galgame2voice.services.memory_layers import classify_memory_layer

router = APIRouter(tags=["characters"])


async def _get_memory_session(conn: aiosqlite.Connection, session_id: str | None) -> tuple[Any | None, str]:
    """Returns the stored session and the user_id chat uses for its memories (same rule as build_chat_context)."""
    session = await crud.get_session(conn, session_id) if session_id else None
    return session, session.user_id if session and session.user_id else "default_user"


async def _resolve_memory_target(
    conn: aiosqlite.Connection,
    session_id: str | None,
    character_id: int | None,
) -> tuple[str, Any | None, int]:
    """Resolves (user_id, bound_profile_or_None, memory_owner_char_id) identically across memories & relationship APIs."""
    session, user_id = await _get_memory_session(conn, session_id)
    # Chat sends the browser's bound voice with every message and prefers it over the stored session
    # (chat_service resolves request -> tts_options -> session), so these endpoints follow the same order.
    hinted = await crud.get_voice_profile(conn, character_id) if character_id else None
    profile = await _resolve_context_voice_profile(conn, session, None, active_profile=hinted)
    resolved_char_id = memory_owner_id(profile.id if profile else None)
    return user_id, profile, resolved_char_id


def _format_memory_item(mem: Any) -> dict[str, Any]:
    """Serializes one UserMemoryResponse to the API memory item shape."""
    return {
        "id": mem.id,
        "category": mem.category,
        "fact_value": mem.fact_value,
        "layer": classify_memory_layer(mem.category, mem.fact_key),
        "fulfilled": bool(getattr(mem, "fulfilled_at", None)),
    }


def _count_promises(memories: list[Any]) -> dict[str, int]:
    """Counts active vs fulfilled promises from a character's memory list."""
    active = 0
    fulfilled = 0
    for mem in memories:
        if classify_memory_layer(mem.category, mem.fact_key) == "promise":
            if getattr(mem, "fulfilled_at", None):
                fulfilled += 1
            else:
                active += 1
    return {"active": active, "fulfilled": fulfilled}


def _build_affection_summary(affection: Any, behavior_config: Any) -> dict[str, Any]:
    """Computes clamped affection summary with level progress and custom/default stage name."""
    score = max(0, min(100, int(affection.affection_score)))
    level, default_level_name = crud.calculate_affection_level(score)
    custom_stage = behavior_config.resolve_stage(score) if behavior_config is not None else None
    stage_name = custom_stage.display_name if custom_stage is not None else default_level_name

    if level >= 5:
        next_level_score: int | None = None
        progress_percent = 100
    else:
        current_floor = (level - 1) * 20
        next_level_score = level * 20
        span = next_level_score - current_floor
        progress_percent = max(0, min(100, round((score - current_floor) * 100 / span)))

    return {
        "score": score,
        "level": level,
        "stage_name": stage_name,
        "next_level_score": next_level_score,
        "progress_percent": progress_percent,
        "interaction_count": int(affection.interaction_count),
    }


class CharacterMemoryPatchRequest(BaseModel):
    fact_value: str | None = None
    fulfilled: bool | None = None

    @field_validator("fulfilled", mode="before")
    @classmethod
    def _strict_optional_bool(cls, value: Any) -> bool | None:
        if value is None:
            return None
        if not isinstance(value, bool):
            raise ValueError("fulfilled must be a boolean")
        return value


@router.get(
    "/memories",
    summary="List Character Memories",
    description="Lists the long-term memories of the character the given session chats with, newest first.",
)
async def list_character_memories_endpoint(
    session_id: str | None = Query(default=None, max_length=128, description="Current session ID"),
    character_id: int | None = Query(
        default=None, ge=1, description="Voice profile the browser session is bound to (chat sends it, so it wins)"
    ),
) -> dict[str, Any]:
    async with get_db() as conn:
        user_id, profile, resolved_char_id = await _resolve_memory_target(conn, session_id, character_id)
        memories = await crud.list_character_memories(conn, user_id, resolved_char_id)
        return {
            "character_id": resolved_char_id,
            "character_name": profile.name if profile else None,
            "memories": [_format_memory_item(mem) for mem in memories],
        }


@router.get(
    "/relationship",
    summary="Get Character Relationship Summary",
    description="Returns affection progress, unlocked milestones, and active/fulfilled promise counts for the current character.",
)
async def get_character_relationship_endpoint(
    session_id: str | None = Query(default=None, max_length=128, description="Current session ID"),
    character_id: int | None = Query(
        default=None, ge=1, description="Voice profile the browser session is bound to (chat sends it, so it wins)"
    ),
) -> dict[str, Any]:
    async with get_db() as conn:
        user_id, profile, resolved_char_id = await _resolve_memory_target(conn, session_id, character_id)
        memories = await crud.list_character_memories(conn, user_id, resolved_char_id)
        promises = _count_promises(memories)
        if profile is None:
            return {
                "character_id": None,
                "character_name": None,
                "has_behavior_pack": False,
                "affection": None,
                "milestones": [],
                "promises": promises,
            }

        affection = await crud.get_character_affection(conn, user_id=user_id, character_id=profile.id)
        if affection is None:
            affection = crud._build_default_affection_response(user_id=user_id, character_id=profile.id)

        is_lookalike = await _is_lookalike_voice(conn, profile.name, profile)

    if is_lookalike:
        behavior_config, has_behavior_pack = GENERIC_DEFAULT_BEHAVIOR, False
    else:
        behavior_config, has_behavior_pack = await asyncio.to_thread(
            resolve_character_behavior_with_source, profile.name
        )

    affection_summary = _build_affection_summary(affection, behavior_config)
    unlocked_set = set(affection.unlocked_dialogues or ())
    milestones = [
        {
            "level": ms.level,
            "title": ms.title or ms.id,
            "unlocked": (
                ms.id in unlocked_set
                or ms.is_reached(affection_summary["level"], affection_summary["score"])
            ),
            "description": ms.prompt_unlock or ms.chinese or "",
        }
        for ms in behavior_config.milestones
    ]

    return {
        "character_id": profile.id,
        "character_name": profile.name,
        "has_behavior_pack": has_behavior_pack,
        "affection": affection_summary,
        "milestones": milestones,
        "promises": promises,
    }


@router.patch(
    "/{character_id}/memories/{memory_id}",
    summary="Edit Character Memory or Toggle Promise Fulfillment",
    description="Updates a memory's text value (syncing nickname) and/or toggles fulfillment status for promise memories.",
)
async def patch_character_memory_endpoint(
    character_id: int,
    memory_id: int,
    req: CharacterMemoryPatchRequest,
    session_id: str | None = Query(default=None, max_length=128, description="Current session ID"),
) -> dict[str, Any]:
    if req.fact_value is None and req.fulfilled is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="请至少提供要修改的记忆内容或完成状态",
        )

    cleaned_value: str | None = None
    if req.fact_value is not None:
        cleaned_value = req.fact_value.strip()
        if not cleaned_value:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="记忆内容不能为空",
            )
        if len(cleaned_value) > 200:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="记忆内容不能超过 200 个字符",
            )

    async with get_db() as conn:
        _, user_id = await _get_memory_session(conn, session_id)
        try:
            updated = await crud.update_character_memory(
                conn,
                memory_id,
                user_id,
                character_id,
                fact_value=cleaned_value,
                fulfilled=req.fulfilled,
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=str(exc),
            ) from exc

    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="这条记忆不存在或已被删除",
        )
    return _format_memory_item(updated)


@router.delete(
    "/{character_id}/memories/{memory_id}",
    summary="Delete Character Memory",
    description="Deletes one memory of the given character, clearing the matching custom_nickname.",
)
async def delete_character_memory_endpoint(
    character_id: int,
    memory_id: int,
    session_id: str | None = Query(default=None, max_length=128, description="Current session ID"),
) -> dict[str, Any]:
    async with get_db() as conn:
        _, user_id = await _get_memory_session(conn, session_id)
        if not await crud.delete_character_memory(conn, memory_id, user_id, character_id):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="这条记忆不存在或已被删除",
            )
    return {"status": "deleted"}
