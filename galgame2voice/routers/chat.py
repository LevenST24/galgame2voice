"""
Chat Router for galgame2voice.
Provides real-time SSE streaming endpoint (/api/chat/stream) and
session history management endpoints.
"""

import asyncio
import json
import sqlite3
import aiosqlite
import logging
import time
from typing import Any
import uuid
from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse

from galgame2voice.services.builtin_characters import (
    ensure_builtin_characters,
    get_builtin_character_by_query,
)
from galgame2voice.services.character_identity import AmbiguousProfileName, identity_key, resolve_profile_for_query
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.chat_pipelines.line_edit import NoJapaneseError, edit_line
from galgame2voice.services.chat_pipelines.chat_title import name_chat
from galgame2voice.services.chat_pipelines.reply_ideas import NoIdeasError, think_of_ideas
from galgame2voice.services.chat_pipelines.reply_redo import swap_reply, take_back_exchange
from galgame2voice.services.chat_pipelines.turn_ownership import turn_in_progress
from galgame2voice.services.chat_pipelines.tts_pipeline import TTS_JOB_TIMEOUT_SECONDS
from galgame2voice.services.chat_backup import (
    export_chat_backup,
    import_timestamp,
    restore_companion_backup,
)
from galgame2voice.services.gpt_sovits_client import validate_user_tts_options
from galgame2voice.services.pictures import picture_path
from galgame2voice.services.saved_lines import restore_star
from galgame2voice.database import crud
from galgame2voice.database.crud_modules.sessions import CHARACTER_NAME_HINT
from galgame2voice.database.crud_modules.session_search import InvalidSearchCursorError
from galgame2voice.database.session import get_db, get_database_path, immediate_transaction

from galgame2voice.config import get_settings
from galgame2voice.utils.error_diagnostics import chat_error_payload
from galgame2voice.utils.error_types import ConfigurationSelectionError
from galgame2voice.utils.logger import sanitize_error_detail
from galgame2voice.routers.chat_schemas import (
    SESSION_ID_MAX_LENGTH,
    ChatImportRequest,
    ChatRequest,
    ChatStreamingResponse,
    LineEditRequest,
    NameChatRequest,
    ReplyIdeasRequest,
    ReplySwapRequest,
    ImportedLine as ImportedLine,
    ImportedMessage as ImportedMessage,
    ImportedSession as ImportedSession,
    SessionForkRequest,
    SessionRenameRequest,
    SessionUpsertRequest,
    _valid_imported_act_item as _valid_imported_act_item,
    sse_event_formatter,
)

logger = logging.getLogger("galgame2voice.routers.chat")

router = APIRouter(tags=["chat"])

# Module-level ChatService instance
_chat_service: ChatService | None = None
_explicit_chat_service: ChatService | None = None


def get_chat_service() -> ChatService:
    """Returns this module's cached ChatService instance."""
    global _chat_service, _explicit_chat_service
    if _explicit_chat_service is not None:
        return _explicit_chat_service
    db_path = get_database_path()
    if _chat_service is None or str(_chat_service.db_path) != str(db_path):
        _chat_service = ChatService(db_path=db_path)
    return _chat_service


def set_chat_service(service: ChatService | None) -> None:
    """Overrides the instance returned by get_chat_service (e.g. in tests)."""
    global _explicit_chat_service
    _explicit_chat_service = service


# ============================================================================
# Request Models
# ============================================================================
# Streaming SSE Endpoint
# ============================================================================


def _validate_chat_request(req: ChatRequest) -> None:
    if not req.prompt or not req.prompt.strip():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Prompt cannot be empty",
        )
    # Defensively normalize and validate session_id
    req.session_id = req.session_id.strip() or "default"
    if len(req.session_id) > SESSION_ID_MAX_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Session ID exceeds maximum length of {SESSION_ID_MAX_LENGTH} characters",
        )
    # A reply asked for again uses the question already saved, whose picture may be gone by now.
    if req.picture and not req.redo_reply_id and picture_path(req.picture) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "这张照片已经不在了，请重新选一次再发送。")
    if req.character_name is not None:
        req.character_name = req.character_name.strip() or None
    if req.provider_id is not None:
        req.provider_id = req.provider_id.strip() or None

    try:
        validate_user_tts_options(req.tts_options)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


def _resolve_request_tts_options(req: ChatRequest) -> dict[str, Any]:
    tts_opts = dict(req.tts_options or {})
    if req.preset:
        tts_opts["preset"] = req.preset
    if req.ai_adaptive_voice is not None:
        tts_opts["ai_adaptive_voice"] = req.ai_adaptive_voice
    return tts_opts


@router.post("/api/chat/prepare", summary="Open the model connection before the message is sent")
async def prepare_chat_endpoint() -> dict[str, str]:
    """Called while the player types; answers at once and never reports a problem."""
    from galgame2voice.adapters.llm.connection_prewarm import schedule_connection_prewarm

    try:
        adapter, *_ = await get_chat_service()._get_active_llm_adapter()
        schedule_connection_prewarm(adapter)
    except Exception as exc:
        logger.debug("Skipped preparing the model connection: %s", type(exc).__name__)
    return {"status": "ok"}


@router.post("/api/chat/stream", summary="Real-time SSE bilingual streaming chat")
async def chat_stream_endpoint(req: ChatRequest, request: Request) -> StreamingResponse:
    """
    Server-Sent Events endpoint streaming real-time Chinese delta text
    and synthesized Japanese audio chunks.
    """
    _validate_chat_request(req)
    tts_opts = _resolve_request_tts_options(req)

    cancel_event = asyncio.Event()
    service = get_chat_service()
    event_gen = service.stream_chat(
        prompt=req.prompt.strip(),
        session_id=req.session_id,
        character_name=req.character_name,
        voice_profile_id=req.voice_profile_id,
        provider_id=req.provider_id,
        tts_options=tts_opts,
        cancel_event=cancel_event,
        system_prompt=req.system_prompt,
        temperature=req.temperature,
        max_context=req.max_context,
        top_p=req.top_p,
        max_tokens=req.max_tokens,
        frequency_penalty=req.frequency_penalty,
        presence_penalty=req.presence_penalty,
        ai_adaptive_voice=req.ai_adaptive_voice,
        outfit=req.outfit,
        retry_of_message_id=req.retry_of_message_id,
        resend=req.resend,
        redo_reply_id=req.redo_reply_id,
        redo_edited=req.redo_edited,
        redo_wish=req.redo_wish,
        interrupt_voice_tail=req.interrupt_voice_tail,
        utc_offset_minutes=req.utc_offset_minutes,
        picture=req.picture,
    )

    return ChatStreamingResponse(
        sse_event_formatter(event_gen, cancel_event=cancel_event),
        cancel_event=cancel_event,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-G2V-Progress-Policy": "1",
            "X-G2V-Voice-Job-Timeout-Ms": str(round(TTS_JOB_TIMEOUT_SECONDS * 1000)),
        },
    )


# ============================================================================
# Session & Message History Endpoints
# ============================================================================




async def _profile_id_for_backup_character(profile_rows: list[Any], character_name: str) -> int | None:
    """A backup made before a pack rename names the character by a name the pack now keeps in ``aliases``."""
    # CharacterManager.get_character treats "default" as the default-pack sentinel, not an alias.
    if identity_key(character_name) == "default":
        return None
    builtin_spec = get_builtin_character_by_query(character_name)
    if builtin_spec is not None:
        target_pkg = identity_key(builtin_spec.id)
        for row in profile_rows:
            pkg_id = row["package_id"] if "package_id" in row.keys() else None
            if pkg_id and identity_key(str(pkg_id)) == target_pkg:
                return int(row["id"])
    try:
        profile, _, _ = await asyncio.to_thread(resolve_profile_for_query, profile_rows, character_name)
    except AmbiguousProfileName:
        return None
    return int(profile["id"]) if profile is not None else None


@router.post("/api/chat/import", summary="Import chat history into new sessions atomically")
async def import_chat_sessions(req: ChatImportRequest) -> dict[str, Any]:
    """Restore model context as well as browser display, without overwriting IDs."""
    restored_sessions: list[dict[str, Any]] = []
    message_ids: dict[str, list[int]] = {}
    restored_stars = 0
    names = {message.picture for session in req.sessions for message in session.messages if message.picture}
    pictures = await asyncio.to_thread(lambda: {name for name in names if picture_path(name) is not None})
    async with get_db() as conn, immediate_transaction(conn):
        profile_rows = list(await (await conn.execute("SELECT * FROM voice_profiles")).fetchall())
        existing_keys = {identity_key(str(row["name"] or "")) for row in profile_rows}
        existing_pkgs = {
            identity_key(str(row["package_id"]))
            for row in profile_rows
            if "package_id" in row.keys() and row["package_id"]
        }
        needs_builtin = False
        referenced_names = [s.character_name for s in req.sessions if s.character_name]
        if isinstance(req.companion, dict):
            for bucket in ("memories", "affection", "diary"):
                entries = req.companion.get(bucket)
                if isinstance(entries, list):
                    referenced_names.extend(
                        e.get("character_name")
                        for e in entries
                        if isinstance(e, dict) and isinstance(e.get("character_name"), str)
                    )
        for raw_name in referenced_names:
            spec = get_builtin_character_by_query(raw_name)
            if spec is not None and identity_key(spec.id) not in existing_pkgs and identity_key(spec.name) not in existing_keys:
                needs_builtin = True
                break
        if needs_builtin:
            await ensure_builtin_characters(conn)
            profile_rows = list(await (await conn.execute("SELECT * FROM voice_profiles")).fetchall())
        profiles_by_name: dict[str, int | None] = {}
        for row in profile_rows:
            key = identity_key(str(row["name"] or ""))
            if not key:
                continue
            profiles_by_name[key] = None if key in profiles_by_name else int(row["id"])

        for session in req.sessions:
            existing = await (await conn.execute("SELECT id FROM sessions WHERE id = ?", (session.id,))).fetchone()
            if existing:
                raise HTTPException(409, "导入的会话已存在，原记录未修改。请刷新查看后再决定是否导入另一份副本。")
            # Profile IDs are installation-specific; restore binding only when
            # exactly one local voice profile matches the exported character name.
            char_key = identity_key(session.character_name or "")
            if char_key and session.character_name and char_key not in profiles_by_name:
                profiles_by_name[char_key] = await _profile_id_for_backup_character(profile_rows, session.character_name)
            voice_profile_id = profiles_by_name.get(char_key) if char_key else None
            settings = {**session.settings, "voiceProfileId": voice_profile_id}
            if voice_profile_id is None and session.character_name:
                # Characters may be installed after the backup; keep the name so later backups still carry it.
                settings[CHARACTER_NAME_HINT] = session.character_name
            system_prompt = settings.get("systemPrompt")
            if system_prompt is not None and not isinstance(system_prompt, str):
                raise HTTPException(422, "人设提示词应为文字，当前记录未修改。")
            await conn.execute(
                "INSERT INTO sessions (id, channel, title, voice_profile_id, settings_json, custom_system_prompt, created_at, updated_at) "
                "VALUES (?, 'web', ?, ?, ?, ?, ?, ?)",
                (session.id, session.title, voice_profile_id, json.dumps(settings, ensure_ascii=False), system_prompt,
                 import_timestamp(session.created_at), import_timestamp(session.updated_at)),
            )
            await conn.executemany(
                "INSERT INTO messages (session_id, role, content_chinese, content_japanese, created_at, lines_json, picture) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(session.id, message.role, message.content, message.japanese, import_timestamp(message.ts),
                  json.dumps([line.to_persisted_dict() for line in message.lines], ensure_ascii=False) if message.lines is not None else None,
                  message.picture if message.picture in pictures else "")
                 for message in session.messages],
            )
            # The browser swaps the other database's message ids in its copy for these, in order.
            rows = await (await conn.execute("SELECT id FROM messages WHERE session_id = ? ORDER BY id", (session.id,))).fetchall()
            message_ids[session.id] = [int(row["id"]) for row in rows]
            for message_id, message in zip(message_ids[session.id], session.messages, strict=True):
                for line_index in sorted(message.starred):
                    restored_stars += await restore_star(conn, message_id, line_index)
            if voice_profile_id is not None:
                restored_sessions.append({"id": session.id, "voice_profile_id": voice_profile_id})

        companion_result: dict[str, int] | None = None
        if req.companion is not None:
            companion_result = await restore_companion_backup(
                conn,
                req.companion,
                profile_rows=profile_rows,
            )

    response: dict[str, Any] = {
        "status": "ok",
        "count": len(req.sessions),
        "restored_sessions": restored_sessions,
        "message_ids": message_ids,
    }
    if restored_stars:
        response["restored_stars"] = restored_stars
    if pictures:
        response["restored_pictures"] = len(pictures)
    if companion_result is not None:
        response["restored_memories"] = companion_result["restored_memories"]
        response["restored_affection"] = companion_result["restored_affection"]
        if companion_result.get("restored_diary"):
            response["restored_diary"] = companion_result["restored_diary"]
    return response


@router.get("/api/chat/export", summary="Export complete portable chat history")
async def export_chat_sessions() -> dict[str, Any]:
    return await export_chat_backup()


@router.get("/api/chat/sessions", summary="List all chat sessions with metadata")
async def list_chat_sessions(
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """
    Returns list of all conversation sessions from SQLite database in reverse-chronological order,
    including inferred human-readable title, message count, and last message preview.
    """
    async with get_db() as conn:
        sessions = await crud.list_sessions_overview(conn, limit=limit + 1, offset=offset)
        has_more = len(sessions) > limit
        sessions = sessions[:limit]
        results = []
        for s in sessions:
            settings_dict = {}
            if s.get("settings_json"):
                try:
                    settings_dict = json.loads(s["settings_json"])
                except (json.JSONDecodeError, TypeError, ValueError):
                    settings_dict = {}
            # Deleting a voice nulls the column (ON DELETE SET NULL) but not this copy,
            # and the browser merges the copy into its session on every sync.
            if "voiceProfileId" in settings_dict:
                settings_dict["voiceProfileId"] = s.get("voice_profile_id")
            if isinstance(settings_dict, dict):
                settings_dict.pop(CHARACTER_NAME_HINT, None)
            results.append({
                "id": s["id"],
                "title": s.get("title") or "新对话",
                "voice_profile_id": s.get("voice_profile_id"),
                "custom_system_prompt": s.get("custom_system_prompt"),
                "created_at": s.get("created_at"),
                "updated_at": s.get("updated_at"),
                "message_count": s.get("message_count", 0),
                "last_message": s.get("last_message"),
                "settings": settings_dict,
            })
        return {
            "count": len(results),
            "has_more": has_more,
            "sessions": results,
            # Lets a browser tell a chat deleted elsewhere from one only it still has.
            "deleted_session_ids": await crud.deleted_session_ids(conn),
        }


def _validate_non_empty_session_id(session_id: str) -> str:
    clean_id = (session_id or "").strip()
    if not clean_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="session_id cannot be empty",
        )
    return clean_id


def _schedule_session_voice_warmup(voice_profile_id: int | None) -> None:
    """Triggers non-blocking voice pre-warmup when the runtime VoiceManager is initialized."""
    if not isinstance(voice_profile_id, int) or isinstance(voice_profile_id, bool) or voice_profile_id < 1:
        return
    try:
        from galgame2voice.services.voice_manager import get_initialized_voice_manager

        manager = get_initialized_voice_manager()
        if manager is not None:
            manager.schedule_profile_warmup(voice_profile_id)
    except Exception as exc:
        logger.debug("Skipped session voice pre-warmup for profile %s: %s", voice_profile_id, exc)


@router.post("/api/chat/sessions", summary="Create or update conversation session")
async def upsert_chat_session(req: SessionUpsertRequest) -> dict[str, Any]:
    """
    Creates or updates a conversation session in SQLite database,
    persisting title and custom generation parameters.
    """
    sess_id = (req.id or "").strip()
    if not sess_id:
        sess_id = f"s_{int(time.time()):x}_{uuid.uuid4().hex[:6]}"

    settings_str = json.dumps(req.settings, ensure_ascii=False) if req.settings is not None else None
    async with get_db() as conn:
        try:
            session_obj = await crud.upsert_session(
                conn=conn,
                session_id=sess_id,
                title=req.title,
                voice_profile_id=req.voice_profile_id,
                custom_system_prompt=req.custom_system_prompt,
                settings_json=settings_str,
                update_voice_binding="voice_profile_id" in req.model_fields_set,
            )
        except crud.SessionDeletedError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from None
    if "voice_profile_id" in req.model_fields_set and session_obj.voice_profile_id is not None:
        _schedule_session_voice_warmup(session_obj.voice_profile_id)
    return {
        "status": "ok",
        "session": session_obj.model_dump(),
    }


@router.patch("/api/chat/sessions/{session_id}", summary="Rename conversation session")
async def rename_chat_session(session_id: str, req: SessionRenameRequest) -> dict[str, Any]:
    """Renames an existing conversation session title without modifying other session fields."""
    clean_id = _validate_non_empty_session_id(session_id)
    async with get_db() as conn:
        updated = await crud.rename_session(conn, clean_id, req.title)
    if updated is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session '{clean_id}' not found",
        )
    return updated


@router.post("/api/chat/sessions/{session_id}/fork", summary="Fork a conversation session into a new branch")
async def fork_chat_session(
    session_id: str,
    req: SessionForkRequest | None = None,
) -> dict[str, Any]:
    """Creates a new branch session copying settings and messages up to an optional anchor message."""
    clean_id = _validate_non_empty_session_id(session_id)
    payload = req or SessionForkRequest()
    async with get_db() as conn:
        try:
            result = await crud.fork_session(
                conn,
                clean_id,
                up_to_message_id=payload.up_to_message_id,
                title=payload.title,
            )
        except LookupError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from None
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Session '{clean_id}' not found",
        )
    return result


@router.post("/api/chat/sessions/{session_id}/swap-reply", summary="Bring back the reply the last one replaced")
async def swap_chat_reply(session_id: str, req: ReplySwapRequest) -> dict[str, Any]:
    """Undoes 「换个回答」; calling it again with the returned ID brings the newer reply back."""
    clean_id = _validate_non_empty_session_id(session_id)
    try:
        message_id = await swap_reply(get_chat_service().db_path, clean_id, req.reply_id)
    except ConfigurationSelectionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    return {"status": "ok", "message_id": message_id}


@router.post("/api/chat/sessions/{session_id}/take-back", summary="Remove the last message and its reply")
async def take_back_last_exchange(session_id: str, req: ReplySwapRequest) -> dict[str, Any]:
    """「收回」. What the character learned from the message is forgotten too."""
    clean_id = _validate_non_empty_session_id(session_id)
    try:
        await take_back_exchange(get_chat_service().db_path, clean_id, req.reply_id)
    except ConfigurationSelectionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    return {"status": "ok"}


@router.post(
    "/api/chat/sessions/{session_id}/messages/{message_id}/lines/{line_index}", summary="Rewrite one line of a reply")
async def edit_reply_line(session_id: str, message_id: int, line_index: int, req: LineEditRequest) -> dict[str, Any]:
    """「改台词」. The Japanese is translated again; the line has no voice until it is read anew."""
    clean_id = _validate_non_empty_session_id(session_id)
    try:
        return await edit_line(
            get_chat_service(), get_settings().audio_dir, clean_id, message_id, line_index, req.old_text, req.text)
    except ConfigurationSelectionError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from None
    except NoJapaneseError:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "模型没有给出能用的日语，台词没有改，再试一次。") from None
    except asyncio.TimeoutError:
        raise HTTPException(status.HTTP_504_GATEWAY_TIMEOUT, "模型想得太久了，台词没有改，稍后再试一次。") from None
    except Exception as exc:
        logger.warning("Could not rewrite a line of session %s: %s", clean_id, sanitize_error_detail(exc))
        payload = chat_error_payload(exc)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            f"台词没有改：{payload['summary_zh'].rstrip('。')}。{payload['action_zh']}",
        ) from None


@router.post("/api/chat/sessions/{session_id}/reply-ideas", summary="Suggest lines the player could say next")
async def suggest_replies(session_id: str, req: ReplyIdeasRequest) -> dict[str, Any]:
    """「帮我想几句」. Nothing is saved, and the chat may not have started yet."""
    return await _suggest(session_id, req, "这次没想出合适的话，再点一次试试。")


@router.post("/api/chat/sessions/{session_id}/opening-ideas", summary="Suggest situations that suit the character")
async def suggest_openings(session_id: str, req: ReplyIdeasRequest) -> dict[str, Any]:
    """「设个开场 → 按角色想几个」. Nothing is saved."""
    return await _suggest(session_id, req, "这次没想出合适的情景，再点一次试试。", for_opening=True)


async def _suggest(session_id: str, req: ReplyIdeasRequest, nothing: str, *, for_opening: bool = False) -> dict[str, Any]:
    clean_id = _validate_non_empty_session_id(session_id)
    try:
        ideas = await think_of_ideas(
            get_chat_service(), clean_id, req.voice_profile_id, req.avoid, for_opening=for_opening)
    except NoIdeasError:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, nothing) from None
    except asyncio.TimeoutError:
        raise HTTPException(status.HTTP_504_GATEWAY_TIMEOUT, "模型想得太久了，稍后再试一次。") from None
    except Exception as exc:
        logger.warning("Could not think of ideas for session %s: %s", clean_id, sanitize_error_detail(exc))
        payload = chat_error_payload(exc)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"没能想出来：{payload['summary_zh'].rstrip('。')}。{payload['action_zh']}"
        ) from None
    return {"ideas": ideas}


@router.post("/api/chat/sessions/{session_id}/name", summary="Name a chat after what it is about")
async def name_chat_session(session_id: str, req: NameChatRequest) -> dict[str, str]:
    """Nobody waits for this one, so a model that fails just leaves the title as it is."""
    clean_id = _validate_non_empty_session_id(session_id)
    try:
        return {"title": await name_chat(get_chat_service(), clean_id, req.current)}
    except Exception as exc:
        logger.info("Session %s keeps its title: %s", clean_id, sanitize_error_detail(exc))
        return {"title": req.current}


@router.delete("/api/chat/sessions/{session_id}", summary="Delete conversation session")
async def delete_chat_session_by_id(session_id: str) -> dict[str, Any]:
    """
    Deletes a conversation session and all its cascading messages.
    """
    clean_id = _validate_non_empty_session_id(session_id)
    async with get_db() as conn:
        success = await crud.delete_session(conn, clean_id)
        return {
            "status": "deleted" if success else "not_found",
            "session_id": clean_id,
            "success": success,
        }


@router.get("/api/chat/turn-reply", summary="Query assistant reply status for a committed user message")
async def get_turn_reply(
    session_id: str = Query(..., min_length=1, max_length=SESSION_ID_MAX_LENGTH, description="Conversation session ID"),
    user_message_id: int = Query(..., ge=1, description="Committed user message ID"),
) -> dict[str, Any]:
    """
    Look up the assistant reply linked to a specific user message in a session.
    Returns HTTP 200 JSON with session_id, user_message_id, and status:
      - ready: includes message_id (assistant message ID)
      - pending: user message exists, and a turn for this session may still commit the reply
      - unanswered: user message exists without a reply, and no turn for this session runs in
        this process (e.g. the app was closed mid-turn), so the reply will never arrive
      - gone: user message deleted/cleared or does not exist in this session
      - ambiguous: multiple matching replies exist (never return an arbitrary ID)
      - unavailable: database busy/locked (can retry)
    """
    clean_session_id = (session_id or "").strip()
    if not clean_session_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="会话编号不能为空。",
        )

    service = get_chat_service()
    db_path = getattr(service, "db_path", None) or get_database_path()
    # Read before the lookup: a turn that ends in between has already committed its reply.
    in_progress = turn_in_progress(db_path, clean_session_id)
    try:
        async with aiosqlite.connect(db_path, timeout=0.05) as conn:
            conn.row_factory = aiosqlite.Row
            # Brief 50ms busy window avoids spurious 'unavailable' during normal WAL commits,
            # while still failing fast under sustained exclusive locks.
            await conn.execute("PRAGMA busy_timeout = 50;")
            result = await crud.lookup_turn_reply(conn, clean_session_id, user_message_id)
        if result["status"] == "pending" and not in_progress:
            result["status"] = "unanswered"
        return result
    except (sqlite3.OperationalError, aiosqlite.OperationalError) as exc:
        err_msg = str(exc).lower()
        if "busy" in err_msg or "locked" in err_msg:
            return {
                "session_id": clean_session_id,
                "user_message_id": user_message_id,
                "status": "unavailable",
            }
        if "no such table" in err_msg:
            return {
                "session_id": clean_session_id,
                "user_message_id": user_message_id,
                "status": "gone",
            }
        raise


@router.get("/api/chat/search", summary="Search messages across all chat sessions")
async def search_chat_messages(
    q: str = Query(..., description="Search keyword"),
    character_id: int | None = Query(default=None, ge=1, description="Filter by character voice profile ID"),
    role: str | None = Query(default=None, description="Filter by message role ('user' or 'assistant')"),
    limit: int = Query(default=30, ge=1, le=100, description="Max results per page"),
    offset: int = Query(default=0, ge=0, description="Pagination offset"),
    cursor: str | None = Query(
        default=None,
        max_length=512,
        description="next_cursor from the previous page; keeps its place when messages change between pages",
    ),
) -> dict[str, Any]:
    """Read-only cross-session search across bilingual message history."""
    trimmed_q = (q or "").strip()
    if not trimmed_q or len(trimmed_q) > 200:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="q must be between 1 and 200 non-whitespace characters",
        )
    normalized_role: str | None = None
    if role is not None:
        normalized_role = role.strip()
        if normalized_role not in ("user", "assistant"):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="role must be 'user' or 'assistant'",
            )
    try:
        async with get_db() as conn:
            return await crud.search_messages(
                conn,
                trimmed_q,
                character_id=character_id,
                role=normalized_role,
                limit=limit,
                offset=offset,
                cursor=cursor or None,
            )
    except InvalidSearchCursorError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc


@router.get("/api/chat/history", summary="Get session message history")
async def get_chat_history(
    session_id: str = Query(default="default", max_length=SESSION_ID_MAX_LENGTH, description="Conversation session ID"),
    limit: int = Query(default=100, ge=1, le=500, description="Max message count to return"),
    before_id: int | None = Query(default=None, ge=1, description="Return messages older than this message ID"),
) -> dict[str, Any]:
    """
    Returns chronological list of previous messages in the session for UI restoration.
    Supports cursor pagination via before_id to browse arbitrarily long conversation history.
    """
    clean_session_id = (session_id or "").strip() or "default"
    async with get_db() as conn:
        fetched = await crud.get_recent_messages(
            conn, session_id=clean_session_id, limit=limit + 1, before_id=before_id
        )
    has_more = len(fetched) > limit
    messages = fetched[-limit:] if has_more else fetched
    oldest_id = messages[0].id if messages else None
    return {
        "session_id": clean_session_id,
        "count": len(messages),
        "has_more": has_more,
        "oldest_id": oldest_id,
        "messages": [m.model_dump() for m in messages],
    }


@router.delete("/api/chat/history", summary="Clear session message history")
async def clear_chat_history(
    session_id: str = Query(..., max_length=SESSION_ID_MAX_LENGTH, description="Conversation session ID to reset"),
) -> dict[str, Any]:
    """
    Deletes all messages associated with the specified session ID.
    """
    clean_session_id = _validate_non_empty_session_id(session_id)
    async with get_db() as conn:
        cleared = await crud.clear_session_messages(conn, session_id=clean_session_id)
        return {
            "status": "cleared",
            "session_id": clean_session_id,
            "success": cleared,
        }


