"""Explicit repair of one stored or browser-local dialogue line."""

import asyncio
import copy
import json
import logging
import re
import time
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, ValidationError

from galgame2voice.database import crud
from galgame2voice.database.commit_hooks import after_commit
from galgame2voice.database.models import ReplyLineRecord, TtsOptions
from galgame2voice.database.session import get_db, get_database_path, immediate_transaction
from galgame2voice.services.gpt_sovits_client import describe_tts_synthesis_error, normalize_japanese_for_tts
from galgame2voice.services.chat_pipelines.voice_language import is_line_in_chinese, speaks_chinese
from galgame2voice.utils.japanese_phonetics import has_kana, has_vocal_text, normalize_chinese_for_tts
from galgame2voice.services.tts_service import VoiceModelMissingError, VoiceReferenceMissingError
from galgame2voice.services.voice_resolver import VoiceContextUnavailableError
from galgame2voice.services.voice_manager import get_voice_manager
from galgame2voice.services.voice_resources import InsufficientMemoryError
from galgame2voice.services.audio_artifacts import REPAIR_AUDIO_PREFIX, discard_repair_audio
from galgame2voice.services.builtin_characters import is_builtin_profile, is_text_only_profile
from galgame2voice.services.saved_lines import refresh_saved_voice
from galgame2voice.utils.async_tasks import cancel_and_drain
from galgame2voice.services.engine_supervisor import get_engine_supervisor
from galgame2voice.utils.audio_spec import describe_silent_audio_error
from galgame2voice.utils.logger import describe_storage_error

logger = logging.getLogger(__name__)
router = APIRouter()


class LineAudioRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    message_id: int | None = Field(default=None, ge=1)
    line_index: int = Field(ge=0)
    text: str = Field(min_length=1, max_length=2000)
    voice_profile_id: int = Field(ge=1)
    options: TtsOptions | None = None
    emotion: str = Field(default="neutral", max_length=32)
    ai_adaptive_voice: bool = True


async def _stored_line(conn, req: LineAudioRequest):
    row = await (await conn.execute(
        "SELECT role, lines_json, audio_url, content_chinese, content_japanese FROM messages WHERE id=? AND session_id=?",
        (req.message_id, req.session_id),
    )).fetchone()
    if not row or row["role"] != "assistant":
        raise HTTPException(404, "这句历史台词已不存在，请刷新聊天记录后再试。")

    raw_lines = row["lines_json"]
    if raw_lines is None:
        if req.line_index != 0:
            raise HTTPException(404, "这句历史台词已不存在，请刷新聊天记录后再试。")
        stored_ja = row["content_japanese"] or ""
        if stored_ja != req.text:
            raise HTTPException(409, "这句台词内容已变化，原音频未修改，请重新打开「对话记录」后再试。")
        line = {
            "index": 0,
            "zh": row["content_chinese"] or "",
            "ja": stored_ja,
            "emotion": "neutral",
            "act": {},
            "audio": {"status": "skipped", "chunks": []},
        }
        try:
            validated = ReplyLineRecord.model_validate(line)
            line = validated.model_dump(exclude_unset=True)
        except ValidationError as exc:
            raise HTTPException(422, "这句历史台词超出单句规格，无法生成规范台词记录，原音频与文字已保留。") from exc
        legacy_snapshot = {
            "content_chinese": row["content_chinese"] or "",
            "content_japanese": stored_ja,
            "audio_url": row["audio_url"] or "",
        }
        return [line], line, legacy_snapshot

    try:
        parsed = json.loads(raw_lines) if isinstance(raw_lines, str) else raw_lines
        if not isinstance(parsed, list):
            raise HTTPException(422, "历史台词数据损坏，原记录未修改。")
        lines = [ReplyLineRecord.model_validate(item).model_dump(exclude_unset=True) for item in parsed]
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(422, "历史台词数据损坏，原记录未修改。") from exc

    line = next((item for item in lines if item["index"] == req.line_index), None)
    if line is None:
        raise HTTPException(404, "这句历史台词已不存在，请刷新聊天记录后再试。")
    if line["ja"] != req.text:
        raise HTTPException(409, "这句台词内容已变化，原音频未修改，请重新打开「对话记录」后再试。")
    return lines, line, None


async def _synthesize_connected(request: Request, service, text, options):
    async def disconnected():
        while True:
            if (await request.receive())["type"] == "http.disconnect":
                return

    synthesis = asyncio.create_task(service.synthesize_to_file(
        text, options=options, filename_prefix=REPAIR_AUDIO_PREFIX, use_cache=False,
    ))
    watcher = asyncio.create_task(disconnected())
    returned = False
    try:
        done, _ = await asyncio.wait({synthesis, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if watcher in done:
            raise HTTPException(499, "语音生成已取消，原音频与文字已保留。")
        result = await synthesis
        returned = True
        return result
    finally:
        try:
            await cancel_and_drain((synthesis, watcher))
        finally:
            if not returned and synthesis.done() and not synthesis.cancelled() and synthesis.exception() is None:
                await discard_repair_audio(service.audio_dir, synthesis.result()[1])


async def _keep_for_star(db_path, audio_dir, message_id: int, line_index: int) -> None:
    """The line already has its new voice; a star that cannot take it over must not turn that into a failure."""
    try:
        async with get_db(db_path) as conn:
            await refresh_saved_voice(conn, Path(audio_dir), message_id, line_index)
    except Exception as exc:
        logger.warning("Could not update a starred line's voice: %s", type(exc).__name__)


@router.post("/regenerate-line", summary="Regenerate one line with an explicitly selected voice")
async def regenerate_line(req: LineAudioRequest, request: Request, manager: Annotated[Any, Depends(get_voice_manager)]):
    service = manager.tts_service
    db_path = service.db_path or get_database_path()
    if not req.session_id.strip():
        raise HTTPException(422, "会话编号不能为空。")
    text = normalize_japanese_for_tts(req.text)
    if not has_vocal_text(text):
        raise HTTPException(422, "这句没有可配音的日文台词，原记录未修改。")
    async with get_db(db_path) as conn:
        profile = await crud.get_voice_profile(conn, req.voice_profile_id)
        if not profile:
            raise HTTPException(404, "所选音色已不存在，请在角色与会话中重新选择。")
        if is_text_only_profile(profile):
            if is_builtin_profile(profile):
                raise HTTPException(422, f"「{profile.name}」是内置文字角色，不包含语音，无法生成配音。")
            raise HTTPException(422, f"「{profile.name}」未配置语音权重，目前作为文字角色使用，无法生成配音。")
        previous_audio = None
        legacy_snapshot = None
        stored_lines = None
        if req.message_id is not None:
            stored_lines, line, legacy_snapshot = await _stored_line(conn, req)
            previous_audio = copy.deepcopy(line["audio"])

    options = req.options.model_dump(exclude_unset=True) if req.options else {}
    options.update(voice_profile_id=req.voice_profile_id, emotion=req.emotion,
                   ai_adaptive_voice=req.ai_adaptive_voice, _priority=0)
    is_legacy_line = legacy_snapshot is not None or (
        stored_lines is not None
        and len(stored_lines) == 1
        and line["emotion"] == "neutral"
        and not line.get("act")
    )
    if (is_legacy_line and line["zh"] == line["ja"] and not has_kana(line["ja"])) or is_line_in_chinese(
        line["zh"] if stored_lines else None, req.text, chinese_voice=speaks_chinese(profile)
    ):
        # A plain-Chinese reply saved its Chinese as the voiced text; read it as Chinese.
        options["text_lang"] = "zh"
        text = options["_normalized_text"] = normalize_chinese_for_tts(req.text)
    try:
        url, path, size = await _synthesize_connected(request, service, text, options)
    except HTTPException:
        raise
    except VoiceModelMissingError as exc:
        raise HTTPException(
            422,
            "所选音色缺少模型权重，请在「设置中心 → 角色与会话」重新选择角色包的音色、"
            "点「导入角色包」重新导入完整角色包，或用「＋ 新建自定义音色」重新创建。原音频与文字已保留。",
        ) from exc
    except VoiceReferenceMissingError as exc:
        raise HTTPException(
            422,
            "所选音色缺少参考音频，请在「设置中心 → 角色与会话」重新选择角色包的音色，"
            "或用「＋ 新建自定义音色」重新创建。原音频与文字已保留。",
        ) from exc
    except VoiceContextUnavailableError as exc:
        raise HTTPException(503, "音色配置暂时无法读取，请稍后重试。原音频与文字已保留。") from exc
    except Exception as exc:
        logger.warning("Single-line audio regeneration failed: %s", type(exc).__name__)
        client_base_url = getattr(getattr(service, "client", None), "base_url", None)
        guidance = describe_silent_audio_error(
            exc,
            base_url=client_base_url,
            supervisor=get_engine_supervisor(request),
        ) or describe_tts_synthesis_error(exc)
        if not guidance and isinstance(exc, (ValueError, InsufficientMemoryError)) and re.search(r"[\u3400-\u9fff]", str(exc)):
            # The voice could not be prepared (weights rejected, files missing, engine down): say why, as the chat does.
            guidance = str(exc)
        if guidance:
            raise HTTPException(502, f"{guidance}原音频与文字已保留。") from exc
        storage_message = describe_storage_error(exc)
        if storage_message:
            raise HTTPException(507, f"{storage_message}原音频与文字已保留。") from exc
        raise HTTPException(502, "这句语音暂时未能重新生成，原音频与文字已保留。请在设置中心的运行状态检查语音引擎后重试。") from exc
    published = False

    def mark_published():
        nonlocal published
        published = True

    try:
        if size <= 0:
            raise HTTPException(502, "生成的语音为空，原音频与文字已保留。请检查语音引擎后重试。")
        if await request.is_disconnected():
            raise HTTPException(499, "语音生成已取消，原音频与文字已保留。")
        audio = {
            "status": "ready", "generated_at": int(time.time() * 1000),
            "voice_profile_id": req.voice_profile_id, "voice_name": profile.name,
            "chunks": [{"index": 0, "line": req.line_index, "audio_url": url, "sentence": req.text}],
        }
        if req.message_id is not None:
            async with get_db(db_path) as conn:
                async with immediate_transaction(conn):
                    if legacy_snapshot is not None:
                        row = await (await conn.execute(
                            "SELECT role, lines_json, audio_url, content_chinese, content_japanese FROM messages WHERE id=? AND session_id=?",
                            (req.message_id, req.session_id),
                        )).fetchone()
                        if not row or row["role"] != "assistant":
                            raise HTTPException(404, "这句历史台词已不存在，请刷新聊天记录后再试。")
                        zh = row["content_chinese"] or ""
                        ja = row["content_japanese"] or ""
                        if ja != req.text or zh != legacy_snapshot["content_chinese"]:
                            raise HTTPException(409, "这句台词内容已变化，原音频未修改，请重新打开「对话记录」后再试。")
                        if row["lines_json"] is not None or (row["audio_url"] or "") != legacy_snapshot["audio_url"]:
                            raise HTTPException(409, "这句已有其他音频修复结果，未覆盖现有音频，请重新打开「对话记录」检查。")
                        if await request.is_disconnected():
                            raise HTTPException(499, "语音生成已取消，原音频与文字已保留。")
                        line = {
                            "index": 0,
                            "zh": zh,
                            "ja": ja,
                            "emotion": "neutral",
                            "act": {},
                            "audio": audio,
                        }
                        try:
                            validated = ReplyLineRecord.model_validate(line)
                            lines = [validated.model_dump(exclude_unset=True)]
                        except ValidationError as exc:
                            raise HTTPException(422, "这句历史台词超出单句规格，无法生成规范台词记录，原音频与文字已保留。") from exc
                        await conn.execute("UPDATE messages SET lines_json=?, audio_url='' WHERE id=? AND session_id=?",
                                           (json.dumps(lines, ensure_ascii=False), req.message_id, req.session_id))
                    else:
                        lines, line, _ = await _stored_line(conn, req)
                        if line["audio"] != previous_audio:
                            raise HTTPException(409, "这句已有其他音频修复结果，未覆盖现有音频，请重新打开「对话记录」检查。")
                        if await request.is_disconnected():
                            raise HTTPException(499, "语音生成已取消，原音频与文字已保留。")
                        line["audio"] = audio
                        await conn.execute("UPDATE messages SET lines_json=?, audio_url='' WHERE id=? AND session_id=?",
                                           (json.dumps(lines, ensure_ascii=False), req.message_id, req.session_id))
                    after_commit(conn, mark_published)
        published = True
        if req.message_id is not None:
            await _keep_for_star(db_path, service.audio_dir, req.message_id, req.line_index)
        return {"session_id": req.session_id, "message_id": req.message_id, "line_index": req.line_index,
                "voice_profile_id": req.voice_profile_id, "audio": audio, "persisted": req.message_id is not None}
    except HTTPException:
        raise
    except Exception as exc:
        storage_message = describe_storage_error(exc)
        if storage_message:
            raise HTTPException(507, f"{storage_message}原音频与文字已保留。") from exc
        raise
    finally:
        if not published:
            await discard_repair_audio(service.audio_dir, path)
