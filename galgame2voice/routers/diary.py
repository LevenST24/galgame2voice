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
from galgame2voice.database.session import get_db
from galgame2voice.services.chat_pipelines.story_recap import MAX_RECAP_CHARS, change_recap, get_recap
from galgame2voice.services.diary import (
    NoDiaryError,
    NoEntryError,
    NothingToWriteError,
    TextOnlyCharacterError,
    delete_diary,
    list_diary,
    read_diary,
    write_diary,
)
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


def _model_failure(exc: Exception, what: str) -> HTTPException:
    if isinstance(exc, NoDiaryError):
        return HTTPException(status.HTTP_502_BAD_GATEWAY, f"这次{what}，再点一次试试。")
    if isinstance(exc, asyncio.TimeoutError):
        return HTTPException(status.HTTP_504_GATEWAY_TIMEOUT, "模型写得太久了，稍后再试一次。")
    logger.warning("The model could not work on a diary: %s", sanitize_error_detail(exc))
    payload = chat_error_payload(exc)
    return HTTPException(status.HTTP_502_BAD_GATEWAY, f"{what}：{payload['summary_zh'].rstrip('。')}。{payload['action_zh']}")


@router.post("", summary="Have the character write about the newest day of chatting")
async def post_diary(req: DiaryRequest) -> dict[str, Any]:
    try:
        return await write_diary(get_chat_service(), req.session_id, req.voice_profile_id, req.utc_offset_minutes)
    except NothingToWriteError:
        raise HTTPException(status.HTTP_409_CONFLICT, "还没有聊过天，先聊几句再来写日记。") from None
    except Exception as exc:
        raise _model_failure(exc, "没写出来") from None


class RecapRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=SESSION_ID_MAX_LENGTH)
    text: str = Field(max_length=MAX_RECAP_CHARS)


@router.get("/recap", summary="What happened earlier in a long chat, empty while it is short")
async def read_recap(session_id: Annotated[str, Query(min_length=1, max_length=SESSION_ID_MAX_LENGTH)]) -> dict[str, str]:
    async with get_db(get_chat_service().db_path) as conn:
        return {"recap": await get_recap(conn, session_id)}


@router.put("/recap", summary="Change what a character remembers of the earlier part of a long chat")
async def put_recap(req: RecapRequest) -> dict[str, str]:
    async with get_db(get_chat_service().db_path) as conn:
        kept = await change_recap(conn, req.session_id, req.text)
    if kept is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "这段聊天的前情提要已经不在了，请重新打开「日记」。")
    return {"recap": kept}


ProfileId = Annotated[int, PathParam(ge=1)]
Day = Annotated[str, PathParam(pattern=r"^\d{4}-\d{2}-\d{2}$")]


@router.post("/{voice_profile_id}/{day}/reading", summary="The Japanese lines with which the character reads an entry aloud")
async def post_reading(voice_profile_id: ProfileId, day: Day) -> dict[str, Any]:
    try:
        return {"lines": await read_diary(get_chat_service(), voice_profile_id, day)}
    except NoEntryError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "这篇日记已经不在了，请重新打开「日记」。") from None
    except TextOnlyCharacterError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, f"「{exc}」没有语音，不能念日记。") from None
    except Exception as exc:
        raise _model_failure(exc, "没准备好要念的话") from None


@router.delete("/{voice_profile_id}/{day}", summary="Delete a diary entry")
async def remove_diary(voice_profile_id: ProfileId, day: Day) -> dict[str, str]:
    await delete_diary(get_chat_service().db_path, voice_profile_id, day)
    return {"status": "ok"}
