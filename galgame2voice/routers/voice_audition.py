"""REST endpoints for the per-emotion voice audition bench (/api/characters/{character_id}/voice-audition)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from galgame2voice.services.character_emotion_edit import save_character_emotion
from galgame2voice.services.voice_audition import (
    inspect_character_audition,
    synthesize_character_audition,
)
from galgame2voice.services.voice_manager import get_voice_manager

router = APIRouter()


class VoiceAuditionSynthesizeRequest(BaseModel):
    emotion: str = Field(default="", max_length=64)
    text: str = Field(default="")


@router.get(
    "/{character_id}/voice-audition",
    summary="List Character Emotions for Voice Audition",
    description="Returns per-emotion reference audio metadata and static health issues without contacting the TTS engine.",
)
async def get_character_voice_audition(character_id: int) -> dict[str, Any]:
    _, payload, _ = await inspect_character_audition(character_id)
    return payload


@router.post(
    "/{character_id}/voice-audition",
    summary="Synthesize One Voice Audition Sample",
    description="Synthesizes a short sample sentence using the character's weights and the selected emotion reference audio.",
)
async def post_character_voice_audition(
    character_id: int,
    req: VoiceAuditionSynthesizeRequest,
    request: Request,
    manager: Annotated[Any, Depends(get_voice_manager)],
) -> dict[str, Any]:
    return await synthesize_character_audition(
        character_id=character_id,
        emotion=req.emotion,
        text=req.text,
        request=request,
        manager=manager,
    )


@router.put(
    "/{character_id}/emotions",
    summary="Add Or Update One Emotion's Reference Audio",
    description="Multipart form: emotion, text, lang and an optional audio file. Writes the clip and manifest.json of the character's package.",
)
async def put_character_emotion(character_id: int, request: Request) -> dict[str, Any]:
    return await save_character_emotion(character_id, request)
