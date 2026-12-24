"""
Pydantic request/import schemas and SSE streaming response helpers for Chat Router.
"""

import asyncio
import json
import logging
from typing import Annotated, Any, AsyncGenerator, Literal

from anyio import CancelScope
from fastapi.responses import StreamingResponse
from pydantic import AliasChoices, BaseModel, Field, field_validator, model_validator
from starlette.requests import ClientDisconnect

from galgame2voice.services.chat_backup import (
    is_valid_outfit_id,
    validate_adv_settings,
    validate_companion_payload_bounds,
)
from galgame2voice.services.chat_pipelines.line_scanner import FX, MOTIONS, MOVES
from galgame2voice.utils.active_turns import begin_turn, end_turn
from galgame2voice.utils.async_tasks import await_protected, cancel_and_drain
from galgame2voice.utils.logger import describe_database_write_error, sanitize_error_detail
from galgame2voice.utils.sse import format_sse_frame

logger = logging.getLogger("galgame2voice.routers.chat")

PROMPT_MAX_LENGTH = 4000
SESSION_ID_MAX_LENGTH = 128
SESSION_TITLE_MAX_LENGTH = 120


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
    redo_reply_id: int | None = Field(default=None, ge=1, description="「换个回答」: the last reply's ID, replaced once a new one is kept")
    redo_edited: bool = Field(default=False, description="「改这句」: the prompt also replaces the text of the question behind redo_reply_id")
    redo_wish: str = Field(default="", max_length=200, description="「提个要求」: how the player wants the new answer to redo_reply_id to be")
    interrupt_voice_tail: bool = Field(default=False, description="Interrupt a preceding turn on this session when only its tail voice remains")
    picture: str = Field(default="", max_length=64, description="Name of a picture stored through /api/chat/pictures")
    utc_offset_minutes: int | None = Field(default=None, ge=-900, le=900, description="Player's local time minus UTC, in minutes")

    @field_validator("outfit", mode="before")
    @classmethod
    def _validate_outfit(cls, value: Any) -> str | None:
        if not isinstance(value, str) or not value or not is_valid_outfit_id(value):
            return None
        return value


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


class ReplySwapRequest(BaseModel):
    """「换回上一个」 and 「收回」: the ID of the chat's last reply, so that a stale page changes nothing."""

    reply_id: int = Field(ge=1)


class LineEditRequest(BaseModel):
    """「改台词」: the line as the page shows it, so that a stale page changes nothing, and its new words."""

    old_text: str = Field(max_length=10000)
    text: str = Field(min_length=1, max_length=500)

    @field_validator("text")
    @classmethod
    def _one_line(cls, value: str) -> str:
        if not (text := " ".join(value.split())):
            raise ValueError("台词不能为空。")
        return text


class ReplyIdeasRequest(BaseModel):
    """「帮我想几句」: who the chat is with, and what was already offered that the player does not want."""

    voice_profile_id: int | None = Field(default=None, ge=1)
    avoid: list[Annotated[str, Field(max_length=200)]] = Field(default_factory=list, max_length=12)


class NameChatRequest(BaseModel):
    """The title the chat goes by now. Another one in the database means the player named it meanwhile."""

    current: str = Field(max_length=200)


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


ALLOWED_ACT_KEYS = frozenset({"face", "pose", "motion", "move", "blush", "fx", "scene", "place", "aside", "by"})
_ALLOWED_ACT_MOTIONS = frozenset(MOTIONS)
_ALLOWED_ACT_MOVES = frozenset(MOVES)
_ALLOWED_ACT_FX = frozenset(FX)


def _valid_imported_act_item(key: Any, val: Any) -> bool:
    if key == "place":
        return isinstance(val, str) and 1 <= len(val.strip()) and len(val) <= 20
    if key in ("face", "pose", "scene", "by"):
        return isinstance(val, str) and bool(val.strip()) and len(val) <= 120
    if key == "motion":
        return isinstance(val, str) and val in _ALLOWED_ACT_MOTIONS
    if key == "move":
        return isinstance(val, str) and val in _ALLOWED_ACT_MOVES
    if key == "fx":
        return isinstance(val, str) and val in _ALLOWED_ACT_FX
    if key in ("blush", "aside"):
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
    # Lines the player starred, by index; -1 is a whole reply from before lines were stored one by one.
    starred: set[Annotated[int, Field(ge=-1)]] = Field(default_factory=set, max_length=2000)
    # A picture already stored through /api/chat/pictures; one that is not here is left out.
    picture: str = Field(default="", max_length=64)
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
