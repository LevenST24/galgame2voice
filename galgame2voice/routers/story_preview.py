"""Read-only story event trigger preview endpoint mounted under /api/characters."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field, ValidationError, field_validator

from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.schemas.character_behavior import CharacterBehaviorConfig
from galgame2voice.schemas.character_behavior_rules import _reject_bool_int
from galgame2voice.services.character_behavior import (
    evaluate_story_events,
    format_behavior_validation_error,
    select_triggered_story_event,
)

router = APIRouter()


class StoryPreviewRequest(BaseModel):
    """Unsaved behavior config plus simulated turn inputs for read-only story event preview."""

    config: Any
    level: int = Field(default=1, ge=1, le=5)
    message: str = Field(default="", max_length=4000)
    scene: str | None = Field(default=None, max_length=256)
    seen_event_ids: list[str] = Field(default_factory=list, max_length=256)

    @field_validator("level", mode="before")
    @classmethod
    def _no_bool_level(cls, value: Any) -> Any:
        return _reject_bool_int(value)


@router.post(
    "/{character_id}/behavior/story-preview",
    summary="Preview Story Event Trigger",
    description="Validates an unsaved behavior config draft and evaluates which story event would trigger without modifying disk or database.",
)
async def preview_story_events(character_id: int, req: StoryPreviewRequest) -> dict[str, Any]:
    if character_id < 1:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Character with ID {character_id} not found",
        )
    async with get_db() as conn:
        prof = await crud.get_voice_profile(conn, character_id)
    if prof is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Character with ID {character_id} not found",
        )

    if not isinstance(req.config, dict):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="行为配置校验失败：配置根节点必须是 JSON 对象",
        )
    try:
        config = CharacterBehaviorConfig.model_validate(req.config)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"行为配置校验失败：{format_behavior_validation_error(exc)}",
        ) from exc

    selected = select_triggered_story_event(
        config,
        level=req.level,
        user_message=req.message,
        scene_id=req.scene,
        seen_event_ids=req.seen_event_ids,
    )
    checks = evaluate_story_events(
        config,
        level=req.level,
        user_message=req.message,
        scene_id=req.scene,
        seen_event_ids=req.seen_event_ids,
    )

    return {
        "triggered": (
            {
                "id": selected.id,
                "title": selected.title,
                "prompt_hint": selected.prompt_hint,
                "choices": list(selected.choices),
            }
            if selected is not None
            else None
        ),
        "checks": checks,
    }
