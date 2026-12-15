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
from typing import Any, AsyncGenerator, Literal
import uuid
from anyio import CancelScope
from fastapi import APIRouter, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from pydantic import AliasChoices, BaseModel, Field, field_validator, model_validator
from starlette.requests import ClientDisconnect

from galgame2voice.services.character_identity import AmbiguousProfileName, identity_key, resolve_profile_for_query
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.chat_pipelines.line_scanner import FX, MOTIONS, MOVES
from galgame2voice.services.chat_pipelines.turn_ownership import turn_in_progress
from galgame2voice.services.chat_pipelines.tts_pipeline import TTS_JOB_TIMEOUT_SECONDS
from galgame2voice.services.chat_backup import (
    export_chat_backup,
    import_timestamp,
    is_valid_outfit_id,
    restore_companion_backup,
    validate_adv_settings,
    validate_companion_payload_bounds,
)
from galgame2voice.services.gpt_sovits_client import validate_user_tts_options
from galgame2voice.database import crud
from galgame2voice.database.crud_modules.sessions import CHARACTER_NAME_HINT
from galgame2voice.database.session import get_db, get_database_path, immediate_transaction
from galgame2voice.utils.logger import describe_database_write_error, sanitize_error_detail
from galgame2voice.utils.sse import format_sse_frame
from galgame2voice.utils.active_turns import begin_turn, end_turn
from galgame2voice.utils.async_tasks import await_protected, cancel_and_drain

logger = logging.getLogger("galgame2voice.routers.chat")

router = APIRouter(tags=["chat"])

PROMPT_MAX_LENGTH = 4000
SESSION_ID_MAX_LENGTH = 128
SESSION_TITLE_MAX_LENGTH = 120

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

class ChatRequest(BaseModel):
    """Request payload for initiating a streaming chat turn."""

    reply_format: Literal["old", "lines"] = "lines"
    prompt: str = Field(..., min_length=1, max_length=PROMPT_MAX_LENGTH, description="User prompt text")
    session_id: str = Field(default="default", max_length=SESSION_ID_MAX_LENGTH, description="Conversation session identifier")
    stream: bool | None = Field(default=True, description="Whether client requested streaming")
    character_name: str | None = Field(default=None, max_length=100, description="Character persona name override")
    voice_profile_id: int | None = Field(default=None, description="Active voice profile ID for character")
    provider_id: str | None = Field(default=None, max_length=64, description="LLM provider ID override")
    tts_options: dict[str, Any] | None = Field(default=None, description="Inference parameters (speed, top_k, etc.)")
    preset: str | None = Field(default=None, max_length=64, description="TTS Preset name (high_quality, balanced, low_latency)")
    system_prompt: str | None = Field(default=None, max_length=PROMPT_MAX_LENGTH, description="Per-request system prompt override (frontend session persona)")
    temperature: float | None = Field(default=None, ge=0.0, le=2.0, description="Per-request LLM temperature override")
    max_context: int | None = Field(default=None, ge=2, le=100, description="Per-request max history messages override")
    top_p: float | None = Field(default=None, ge=0.0, le=1.0, description="Per-request nucleus sampling override")
    max_tokens: int | None = Field(default=None, ge=16, le=32768, description="Per-request max generated tokens override")
    frequency_penalty: float | None = Field(default=None, ge=-2.0, le=2.0, description="Per-request frequency penalty override")
    presence_penalty: float | None = Field(default=None, ge=-2.0, le=2.0, description="Per-request presence penalty override")
    ai_adaptive_voice: bool | None = Field(default=True, description="Whether AI-driven dynamic voice inference is enabled")
    outfit: str | None = Field(default=None, description="Active character outfit override")
    retry_of_message_id: int | None = Field(default=None, ge=1, description="Original user message ID when resending a failed turn")
    resend: bool = Field(default=False, description="「重新发送」 of the last question, which may answer its unanswered row")
    interrupt_voice_tail: bool = Field(default=False, description="Interrupt a preceding turn on this session when only its tail voice remains")

    @field_validator("outfit", mode="before")
    @classmethod
    def _validate_outfit(cls, value: Any) -> str | None:
        if not isinstance(value, str) or not value or not is_valid_outfit_id(value):
            return None
        return value


# ============================================================================
# Streaming SSE Endpoint
# ============================================================================

class ChatStreamingResponse(StreamingResponse):
    """Own the SSE iterator even when ASGI send fails after a yielded chunk."""

    def __init__(self, content: Any, *, cancel_event: asyncio.Event, **kwargs: Any) -> None:
        self.cancel_event = cancel_event
        super().__init__(content, **kwargs)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        # One response-owned listener consumes ASGI receive in all protocol
        # versions; it also covers disconnects while the next event is pending.
        turn = begin_turn(self.cancel_event)
        sender = asyncio.create_task(self.stream_response(send))
        watcher = asyncio.create_task(self.listen_for_disconnect(receive))
        try:
            done, _ = await asyncio.wait((sender, watcher), return_when=asyncio.FIRST_COMPLETED)
            if sender in done:
                try:
                    await sender
                except OSError as exc:
                    raise ClientDisconnect() from exc
            else:
                await watcher
        finally:
            self.cancel_event.set()
            try:
                await cancel_and_drain((sender, watcher))
            finally:
                try:
                    close = getattr(self.body_iterator, "aclose", None)
                    if close is not None:
                        await await_protected(close())
                finally:
                    end_turn(turn)

    async def stream_response(self, send: Any) -> None:
        try:
            await super().stream_response(send)
        finally:
            # ASGI 2.4 reports disconnect through send(); older servers cancel
            # the request scope. Both paths must close the yielded SSE iterator.
            with CancelScope(shield=True):
                close = getattr(self.body_iterator, "aclose", None)
                if close is not None:
                    await close()


async def sse_event_formatter(
    event_generator: AsyncGenerator[dict[str, Any] | str, None],
    cancel_event: asyncio.Event | None = None,
) -> AsyncGenerator[str, None]:
    """Formats event dictionaries into standard Server-Sent Events SSE text stream."""
    try:
        async for event in event_generator:
            if cancel_event and cancel_event.is_set():
                break
            yield format_sse_frame(event)
    except (asyncio.CancelledError, GeneratorExit):
        if cancel_event:
            cancel_event.set()
        logger.info("SSE client disconnected from stream.")
    except Exception as exc:
        logger.error("Error during SSE streaming: %s", exc, exc_info=True)
        safe_err = describe_database_write_error(exc) or sanitize_error_detail(exc)
        err_data = json.dumps({"error": safe_err or "Streaming encountered an internal error"}, ensure_ascii=False)
        yield f"event: error\ndata: {err_data}\n\n"
    finally:
        if cancel_event:
            cancel_event.set()
        # async-for does not close a generator when the consumer breaks out.
        # Close it explicitly so pipeline locks and history are settled now.
        try:
            close = getattr(event_generator, "aclose", None)
            if close is not None:
                await close()
        except Exception as exc:
            logger.warning("Failed to close SSE source: %s", sanitize_error_detail(exc))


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
        interrupt_voice_tail=req.interrupt_voice_tail,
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

class SessionUpsertRequest(BaseModel):
    """Request payload for creating or modifying a chat session and its settings."""

    id: str | None = Field(default=None, max_length=SESSION_ID_MAX_LENGTH, description="Session ID (auto-generated if omitted)")
    title: str | None = Field(default=None, max_length=200, description="Session display title")
    voice_profile_id: int | None = Field(default=None, description="Bound voice profile ID")
    custom_system_prompt: str | None = Field(default=None, max_length=PROMPT_MAX_LENGTH, description="Custom persona system prompt")
    settings: dict[str, Any] | None = Field(default=None, description="Session-specific generation & voice parameters")


class SessionRenameRequest(BaseModel):
    """Request payload for renaming a chat session."""

    title: str = Field(..., description="New display title for the session (1-120 trimmed characters)")

    @field_validator("title")
    @classmethod
    def _validate_title(cls, value: str) -> str:
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("Session title cannot be empty or whitespace")
        if len(trimmed) > SESSION_TITLE_MAX_LENGTH:
            raise ValueError(f"Session title cannot exceed {SESSION_TITLE_MAX_LENGTH} characters")
        return trimmed


class SessionForkRequest(BaseModel):
    """Request payload for branching an existing chat session from an optional message anchor."""

    up_to_message_id: int | None = Field(
        default=None,
        ge=1,
        description="Copy messages up to and including this server message ID (omit to copy entire session)",
    )
    title: str | None = Field(
        default=None,
        description="Optional custom title for the forked session (1-120 trimmed characters)",
    )

    @field_validator("title")
    @classmethod
    def _validate_optional_title(cls, value: str | None) -> str | None:
        if value is None:
            return None
        trimmed = value.strip()
        if not trimmed:
            raise ValueError("Session title cannot be empty or whitespace")
        if len(trimmed) > SESSION_TITLE_MAX_LENGTH:
            raise ValueError(f"Session title cannot exceed {SESSION_TITLE_MAX_LENGTH} characters")
        return trimmed


ALLOWED_ACT_KEYS = frozenset({"face", "pose", "motion", "move", "blush", "fx"})
_ALLOWED_ACT_MOTIONS = frozenset(MOTIONS)
_ALLOWED_ACT_MOVES = frozenset(MOVES)
_ALLOWED_ACT_FX = frozenset(FX)


def _valid_imported_act_item(key: Any, val: Any) -> bool:
    if key in ("face", "pose"):
        return isinstance(val, str) and bool(val)
    if key == "motion":
        return isinstance(val, str) and val in _ALLOWED_ACT_MOTIONS
    if key == "move":
        return isinstance(val, str) and val in _ALLOWED_ACT_MOVES
    if key == "fx":
        return isinstance(val, str) and val in _ALLOWED_ACT_FX
    if key == "blush":
        return isinstance(val, bool)
    return False


class ImportedLine(BaseModel):
    index: int = Field(ge=0)
    zh: str = Field(default="", max_length=10000)
    ja: str = Field(default="", max_length=10000)
    emotion: str = Field(default="gentle", max_length=32)
    act: dict[str, Any] = Field(default_factory=dict)
    audio: dict[str, Any] | None = None

    @field_validator("act", mode="before")
    @classmethod
    def filter_act_keys(cls, v: Any) -> dict[str, Any]:
        if not isinstance(v, dict):
            return {}
        return {k: val for k, val in v.items() if k in ALLOWED_ACT_KEYS and _valid_imported_act_item(k, val)}

    def to_persisted_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "zh": self.zh,
            "ja": self.ja,
            "emotion": self.emotion,
            "act": self.act,
            "audio": {"status": "skipped", "chunks": []},
        }


class ImportedMessage(BaseModel):
    role: Literal["user", "assistant", "system"]
    content: str = Field(max_length=100000)
    japanese: str = Field(default="", max_length=100000)
    lines: list[ImportedLine] | None = Field(default=None, max_length=2000)
    ts: int | None = Field(default=None, ge=0, le=253402300799000)


class ImportedSession(BaseModel):
    # s_import_ for a backup file; a browser's own chat id when it puts back a chat saved by another
    # install's database (the import still refuses an id this database already has).
    id: str = Field(min_length=1, max_length=SESSION_ID_MAX_LENGTH, pattern=r"^s_[a-zA-Z0-9_]+$")
    title: str = Field(max_length=200)
    messages: list[ImportedMessage] = Field(max_length=10000)
    settings: dict[str, Any] = Field(default_factory=dict)
    character_name: str | None = Field(
        default=None,
        max_length=200,
        validation_alias=AliasChoices("characterName", "character_name"),
    )
    created_at: int | None = Field(default=None, ge=0, le=253402300799000)
    updated_at: int | None = Field(default=None, ge=0, le=253402300799000)

    @field_validator("character_name", mode="before")
    @classmethod
    def normalize_character_name(cls, value: Any) -> str | None:
        if not isinstance(value, str):
            return None
        cleaned = value.strip()
        if not cleaned or len(cleaned) > 200:
            return None
        return cleaned

    @field_validator("settings")
    @classmethod
    def validate_settings(cls, value: dict[str, Any]) -> dict[str, Any]:
        return validate_adv_settings(value)


class ChatImportRequest(BaseModel):
    sessions: list[ImportedSession] = Field(min_length=1, max_length=10000)
    companion: dict[str, Any] | None = None

    @model_validator(mode="after")
    def bounded_unique_sessions(self):
        ids = [session.id for session in self.sessions]
        count = sum(len(session.messages) for session in self.sessions)
        size = sum(
            len(message.content) + len(message.japanese)
            + (len(json.dumps([line.to_persisted_dict() for line in message.lines], ensure_ascii=False)) if message.lines is not None else 0)
            for session in self.sessions for message in session.messages
        )
        companion_size = validate_companion_payload_bounds(self.companion)
        if len(set(ids)) != len(ids) or count > 50000 or size + companion_size > 10_000_000:
            raise ValueError("备份编号重复或数据过大，请拆分后导入，当前记录未修改。")
        return self


async def _profile_id_for_backup_character(profile_rows: list[Any], character_name: str) -> int | None:
    """A backup made before a pack rename names the character by a name the pack now keeps in ``aliases``."""
    # CharacterManager.get_character treats "default" as the default-pack sentinel, not an alias.
    if identity_key(character_name) == "default":
        return None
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
    async with get_db() as conn, immediate_transaction(conn):
        profile_rows = list(await (await conn.execute("SELECT id, name FROM voice_profiles")).fetchall())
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
                "INSERT INTO messages (session_id, role, content_chinese, content_japanese, created_at, lines_json) VALUES (?, ?, ?, ?, ?, ?)",
                [(session.id, message.role, message.content, message.japanese, import_timestamp(message.ts),
                  json.dumps([line.to_persisted_dict() for line in message.lines], ensure_ascii=False) if message.lines is not None else None)
                 for message in session.messages],
            )
            # The browser swaps the other database's message ids in its copy for these, in order.
            rows = await (await conn.execute("SELECT id FROM messages WHERE session_id = ? ORDER BY id", (session.id,))).fetchall()
            message_ids[session.id] = [int(row["id"]) for row in rows]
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
    if companion_result is not None:
        response["restored_memories"] = companion_result["restored_memories"]
        response["restored_affection"] = companion_result["restored_affection"]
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
    async with get_db() as conn:
        return await crud.search_messages(
            conn,
            trimmed_q,
            character_id=character_id,
            role=normalized_role,
            limit=limit,
            offset=offset,
        )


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
    warmup_profile_id: int | None = None
    async with get_db() as conn:
        fetched = await crud.get_recent_messages(
            conn, session_id=clean_session_id, limit=limit + 1, before_id=before_id
        )
        if before_id is None:
            try:
                from galgame2voice.services.voice_manager import get_initialized_voice_manager

                if get_initialized_voice_manager() is not None:
                    session_row = await crud.get_session(conn, clean_session_id)
                    if session_row is not None and session_row.voice_profile_id is not None:
                        warmup_profile_id = session_row.voice_profile_id
            except Exception as exc:
                logger.debug("Session voice warmup lookup skipped for %s: %s", clean_session_id, exc)
    if warmup_profile_id is not None:
        _schedule_session_voice_warmup(warmup_profile_id)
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


