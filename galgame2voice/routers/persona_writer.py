"""「帮我写」 beside the persona box, mounted under /api/characters."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from galgame2voice.routers.chat import get_chat_service
from galgame2voice.services.persona_writer import (
    MAX_CURRENT_CHARS,
    MAX_IDEA_CHARS,
    NoPersonaError,
    write_persona,
)
from galgame2voice.utils.error_diagnostics import chat_error_payload
from galgame2voice.utils.logger import sanitize_error_detail

logger = logging.getLogger(__name__)

router = APIRouter()


class PersonaDraftRequest(BaseModel):
    name: str = Field(default="", max_length=200)
    idea: str = Field(default="", max_length=MAX_IDEA_CHARS)
    current: str = Field(default="", max_length=20000)


@router.post("/persona-draft", summary="Write a persona from a few words, without saving it")
async def draft_persona(req: PersonaDraftRequest) -> dict[str, str]:
    if not req.idea.strip() and not req.current.strip():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "先写几个词说说这个角色是什么样的人。")
    if len(req.current.strip()) > MAX_CURRENT_CHARS:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"人设超过 {MAX_CURRENT_CHARS} 字，重写会丢掉细节，请直接在框里改。")
    try:
        return {"persona": await write_persona(get_chat_service(), req.name, req.idea, req.current)}
    except NoPersonaError:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "这次没写好，再点一次试试。") from None
    except asyncio.TimeoutError:
        raise HTTPException(status.HTTP_504_GATEWAY_TIMEOUT, "模型写得太久了，稍后再试一次。") from None
    except Exception as exc:
        logger.warning("Could not write a persona: %s", sanitize_error_detail(exc))
        payload = chat_error_payload(exc)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"没能写出来：{payload['summary_zh'].rstrip('。')}。{payload['action_zh']}"
        ) from None
