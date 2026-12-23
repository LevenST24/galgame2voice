"""The characters' diaries."""

from __future__ import annotations

import asyncio
import logging
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, status
from fastapi import Path as PathParam
from pydantic import BaseModel, Field

from galgame2voice.routers.chat import get_chat_service
from galgame2voice.routers.chat_schemas import SESSION_ID_MAX_LENGTH
from galgame2voice.services.diary import NoDiaryError, NothingToWriteError, delete_diary, list_diary, write_diary
from galgame2voice.utils.error_diagnostics import chat_error_payload
from galgame2voice.utils.logger import sanitize_error_detail

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/diary", tags=["diary"])


class DiaryRequest(BaseModel):
    """Whose diary: the character of this chat."""

    session_id: str = Field(min_length=1, max_length=SESSION_ID_MAX_LENGTH)
    voice_profile_id: int | None = Field(default=None, ge=1)
    utc_offset_minutes: int = Field(default=0, ge=-900, le=900, description="Player's local time minus UTC, in minutes")


@router.get("", summary="List a character's diary")
async def get_diary(req: Annotated[DiaryRequest, Query()]) -> dict[str, Any]:
    return await list_diary(get_chat_service(), req.session_id, req.voice_profile_id, req.utc_offset_minutes)


@router.post("", summary="Have the character write about the newest day of chatting")
async def post_diary(req: DiaryRequest) -> dict[str, Any]:
    try:
        return await write_diary(get_chat_service(), req.session_id, req.voice_profile_id, req.utc_offset_minutes)
    except NothingToWriteError:
        raise HTTPException(status.HTTP_409_CONFLICT, "还没有聊过天，先聊几句再来写日记。") from None
    except NoDiaryError:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "这次没写出来，再点一次试试。") from None
    except asyncio.TimeoutError:
        raise HTTPException(status.HTTP_504_GATEWAY_TIMEOUT, "模型写得太久了，稍后再试一次。") from None
    except Exception as exc:
        logger.warning("Could not write a diary entry: %s", sanitize_error_detail(exc))
        payload = chat_error_payload(exc)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"没能写出来：{payload['summary_zh'].rstrip('。')}。{payload['action_zh']}"
        ) from None


@router.delete("/{voice_profile_id}/{day}", summary="Delete a diary entry")
async def remove_diary(
    voice_profile_id: Annotated[int, PathParam(ge=1)], day: Annotated[str, PathParam(pattern=r"^\d{4}-\d{2}-\d{2}$")]
) -> dict[str, str]:
    await delete_diary(get_chat_service().db_path, voice_profile_id, day)
    return {"status": "ok"}
