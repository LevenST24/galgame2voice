"""
Per-emotion voice audition coordination and live synthesis service.

Combines on-disk static diagnostics (voice_audition_check) with single-flight live
synthesis via the shared TtsService / GptSovitsClient voice preparation pipeline.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Any

from fastapi import HTTPException, Request, status

from galgame2voice.database import crud
from galgame2voice.database.session import get_database_path, get_db
from galgame2voice.services.audio_artifacts import discard_new_audio_file
from galgame2voice.services.builtin_characters import is_builtin_profile, is_unweighted_package_profile
from galgame2voice.services.character_manager import get_character_manager
from galgame2voice.services.engine_supervisor import get_engine_supervisor
from galgame2voice.services.gpt_sovits_client import (
    TRANSIENT_TTS_ERRORS,
    describe_tts_synthesis_error,
    normalize_japanese_for_tts,
)
from galgame2voice.services.tts_service import (
    TtsService,
    VoiceModelMissingError,
    VoiceReferenceMissingError,
)
from galgame2voice.services.voice_audition_check import (
    BLOCKING_ISSUE_CODES,
    SPEECH_RATE_BOUNDS,
    find_package_folder_for_profile,
    inspect_custom_voice,
    inspect_package_emotions,
    normalize_lang,
    ui_lang_bucket,
)
from galgame2voice.services.voice_resolver import VoiceContextUnavailableError
from galgame2voice.services.voice_resources import InsufficientMemoryError
from galgame2voice.utils.async_tasks import cancel_and_drain
from galgame2voice.utils.audio_spec import describe_silent_audio_error
from galgame2voice.utils.error_diagnostics import refused_by_local_service
from galgame2voice.utils.japanese_phonetics import has_kana, has_vocal_text, is_chinese_voice_text, normalize_chinese_for_tts
from galgame2voice.utils.logger import describe_storage_error

logger = logging.getLogger("galgame2voice.services.voice_audition")

MAX_AUDITION_TEXT_CHARS = 100
AUDITION_AUDIO_PREFIX = "voice"
ENGINE_OFFLINE_MESSAGE = "语音引擎没有连接，请先在「设置中心 → 语音服务」里启动或连接引擎。"
AUDITION_BUSY_MESSAGE = "正在合成另一条试听语音，请等当前试听完成后再试。"
UNWEIGHTED_PACKAGE_MESSAGE = "这个角色包没有配置 GPT/SoVITS 语音权重，目前作为文字角色使用，无法试听。"

_HAS_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_HAS_LATIN_RE = re.compile(r"[A-Za-z]")

__all__ = [
    "AUDITION_BUSY_MESSAGE",
    "BLOCKING_ISSUE_CODES",
    "ENGINE_OFFLINE_MESSAGE",
    "MAX_AUDITION_TEXT_CHARS",
    "SPEECH_RATE_BOUNDS",
    "UNWEIGHTED_PACKAGE_MESSAGE",
    "inspect_character_audition",
    "synthesize_character_audition",
]


def _public_entry(entry: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in entry.items() if not k.startswith("_")}


async def inspect_character_audition(
    character_id: int, *, db_path: str | None = None
) -> tuple[Any, dict[str, Any], list[dict[str, Any]]]:
    """Loads profile and runs static reference-audio inspection (no engine calls)."""
    if character_id < 1:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"找不到编号为 {character_id} 的角色音色。")

    async with get_db(db_path or get_database_path()) as conn:
        prof = await crud.get_voice_profile(conn, character_id)
        if not prof:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"找不到编号为 {character_id} 的角色音色。")
        profiles = await crud.list_voice_profiles(conn)

    if is_builtin_profile(prof):
        payload = {
            "character_id": prof.id,
            "character_name": prof.name,
            "kind": "builtin",
            "is_builtin": True,
            "text_only": True,
            "default_lang": ui_lang_bucket(prof.prompt_lang),
            "message": f"「{prof.name}」是内置文字角色，不包含语音，无法试听。",
            "emotions": [],
        }
        return prof, payload, []

    unweighted_pack = is_unweighted_package_profile(prof)
    char_mgr = get_character_manager()

    def _inspect_sync() -> tuple[str, list[dict[str, Any]], str]:
        pkg, folder = find_package_folder_for_profile(prof, profiles, char_mgr)
        if pkg is not None and folder is not None:
            entries, default_lang = inspect_package_emotions(pkg, folder, prof)
            return "package", entries, default_lang
        if unweighted_pack:
            return "package", [], ui_lang_bucket(prof.prompt_lang)
        entries, default_lang = inspect_custom_voice(prof)
        return "custom", entries, default_lang

    kind, raw_entries, default_lang = await asyncio.to_thread(_inspect_sync)
    public_entries = [_public_entry(e) for e in raw_entries]
    if unweighted_pack:
        for entry in public_entries:
            entry["playable"] = False
    payload = {
        "character_id": prof.id,
        "character_name": prof.name,
        "kind": kind,
        "is_builtin": False,
        "text_only": unweighted_pack,
        "default_lang": default_lang,
        "message": UNWEIGHTED_PACKAGE_MESSAGE if unweighted_pack else None,
        "emotions": public_entries,
    }
    return prof, payload, raw_entries


def _infer_sample_text_lang(text: str, fallback_lang: str) -> str:
    if has_kana(text):
        return "ja"
    if is_chinese_voice_text(text):
        return "zh"
    if _HAS_CJK_RE.search(text):
        return "zh" if ui_lang_bucket(fallback_lang) == "zh" else "ja"
    if _HAS_LATIN_RE.search(text):
        return "en"
    return normalize_lang(fallback_lang, default="ja")


def _is_engine_offline_error(exc: Exception, base_url: str | None) -> bool:
    if isinstance(exc, TRANSIENT_TTS_ERRORS):
        return True
    if base_url and refused_by_local_service(exc, base_url):
        return True
    msg = str(exc)
    lower = msg.lower()
    return any(tok in lower for tok in ("status 503", "is offline", "connecterror")) or "语音引擎还没准备好" in msg


async def _synthesize_audition_connected(
    request: Request, service: TtsService, text: str, options: dict[str, Any]
) -> tuple[str, Path, int]:
    async def disconnected() -> None:
        while True:
            if (await request.receive())["type"] == "http.disconnect":
                return

    synthesis = asyncio.create_task(
        service.synthesize_to_file(text, options=options, filename_prefix=AUDITION_AUDIO_PREFIX, use_cache=False)
    )
    watcher = asyncio.create_task(disconnected())
    returned = False
    try:
        done, _ = await asyncio.wait({synthesis, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if watcher in done:
            raise HTTPException(499, "语音试听已取消。")
        result = await synthesis
        returned = True
        return result
    finally:
        try:
            await cancel_and_drain((synthesis, watcher))
        finally:
            if not returned and synthesis.done() and not synthesis.cancelled() and synthesis.exception() is None:
                await discard_new_audio_file(synthesis.result()[1])


def _get_audition_lock(request: Request) -> asyncio.Lock:
    lock = getattr(request.app.state, "voice_audition_lock", None)
    if lock is None:
        lock = request.app.state.voice_audition_lock = asyncio.Lock()
    return lock


async def synthesize_character_audition(
    *, character_id: int, emotion: str, text: str, request: Request, manager: Any
) -> dict[str, Any]:
    """Validates emotion + text, enforces single-flight concurrency, and synthesizes one audition clip."""
    clean_emotion = (emotion or "").strip()
    clean_text = (text or "").strip()
    if not clean_emotion:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "请指定要试听的情绪。")
    if not clean_text:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "试听样句不能为空，请输入要试听的台词。")
    if len(clean_text) > MAX_AUDITION_TEXT_CHARS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            f"试听样句最多 {MAX_AUDITION_TEXT_CHARS} 字，当前 {len(clean_text)} 字，请缩短后再试听。",
        )

    service: TtsService = manager.tts_service
    prof, payload, raw_entries = await inspect_character_audition(character_id, db_path=service.db_path or get_database_path())
    if payload["text_only"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, payload["message"])

    entry = next((item for item in raw_entries if item["emotion"] == clean_emotion), None) or next(
        (item for item in raw_entries if item["emotion"].lower() == clean_emotion.lower()), None
    )
    if entry is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"角色「{prof.name}」没有名为「{clean_emotion}」的情绪参考音频。")

    blocking = [item for item in entry["issues"] if item["code"] in BLOCKING_ISSUE_CODES]
    if blocking:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "；".join(item["message"] for item in blocking))

    if not str(prof.gpt_weights_path or "").strip() or not str(prof.sovits_weights_path or "").strip():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "当前音色缺少 GPT 或 SoVITS 模型权重，无法试听。")

    text_lang = _infer_sample_text_lang(clean_text, entry["lang"])
    synth_text = normalize_japanese_for_tts(clean_text) if text_lang == "ja" else clean_text
    if not has_vocal_text(synth_text):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "试听样句没有可朗读的文字，请补充台词后再试。")

    # Reject concurrent audition requests with 409 rather than queuing stale clips behind GPU work.
    lock = _get_audition_lock(request)
    if lock.locked():
        raise HTTPException(status.HTTP_409_CONFLICT, AUDITION_BUSY_MESSAGE)

    async with lock:
        health = await service.client.check_health()
        if not health.get("connected") and health.get("status") != "busy":
            logger.info("Voice audition skipped: engine unreachable at %s (%s)", health.get("url"), health.get("status"))
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, ENGINE_OFFLINE_MESSAGE)

        options: dict[str, Any] = {
            "voice_profile_id": prof.id,
            "emotion": entry["emotion"],
            "ai_adaptive_voice": True,
            "text_lang": text_lang,
            "_priority": 0,
        }
        if text_lang == "zh":
            options["_normalized_text"] = normalize_chinese_for_tts(clean_text)
        if entry.get("_resolved_audio_path"):
            options["ref_audio_path"] = entry["_resolved_audio_path"]
            options["prompt_text"] = entry["text"]
            options["prompt_lang"] = entry["lang"]

        client_base_url = getattr(getattr(service, "client", None), "base_url", None)
        try:
            url, path, size = await _synthesize_audition_connected(request, service, synth_text, options)
        except HTTPException:
            raise
        except (VoiceModelMissingError, VoiceReferenceMissingError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from None
        except VoiceContextUnavailableError:
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "音色配置暂时无法读取，请稍后重试。") from None
        except Exception as exc:
            if _is_engine_offline_error(exc, client_base_url):
                logger.info("Voice audition unavailable (engine offline): %s", type(exc).__name__)
                raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, ENGINE_OFFLINE_MESSAGE) from None
            logger.warning("Voice audition synthesis failed: %s", type(exc).__name__)
            guidance = describe_silent_audio_error(
                exc, base_url=client_base_url, supervisor=get_engine_supervisor(request)
            ) or describe_tts_synthesis_error(exc)
            if not guidance and isinstance(exc, (ValueError, InsufficientMemoryError)) and _HAS_CJK_RE.search(str(exc)):
                guidance = str(exc)
            if guidance:
                raise HTTPException(status.HTTP_502_BAD_GATEWAY, guidance) from None
            storage_message = describe_storage_error(exc)
            if storage_message:
                raise HTTPException(507, storage_message) from None
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY,
                "试听语音暂时未能合成，请在「设置中心 → 运行状态」检查语音引擎后重试。",
            ) from None

        if size <= 0:
            await discard_new_audio_file(path)
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "生成的试听语音为空，请检查语音引擎后重试。")

        synth_dur = await TtsService.async_get_audio_duration(path)
        return {
            "character_id": prof.id,
            "character_name": prof.name,
            "emotion": entry["emotion"],
            "text": clean_text,
            "audio_url": url,
            "size_bytes": size,
            "duration_s": round(synth_dur, 2) if synth_dur is not None else None,
        }
