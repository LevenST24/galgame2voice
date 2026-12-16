"""Turn setup, adapter/voice-profile resolution, and background bookkeeping helpers for ChatService."""

import asyncio
import logging
from typing import Any

import aiosqlite

from galgame2voice.adapters.base import BaseLLMAdapter, clean_model_name, configured_reasoning_effort
from galgame2voice.adapters.registry import PROVIDER_PRESETS, get_llm_adapter, get_provider_preset
from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db
from galgame2voice.services.character_identity import AmbiguousProfileName
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
from galgame2voice.services.chat_pipelines.turn_persistence import TurnUnavailableError
from galgame2voice.services.memory_service import MemoryService
from galgame2voice.services.voice_selection import select_voice_profile
from galgame2voice.utils.error_diagnostics import ConfigurationSelectionError

logger = logging.getLogger("galgame2voice.services.chat_service")


def spawn_background(bg_tasks: set[asyncio.Task[Any]], coro: Any) -> None:
    """Runs a coroutine in the background with strong ref + error logging."""
    try:
        task = asyncio.create_task(coro)
        bg_tasks.add(task)

        def _on_done(t: asyncio.Task[Any]) -> None:
            bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc:
                    logger.warning("Background task raised unhandled exception: %s", exc)

        task.add_done_callback(_on_done)
    except RuntimeError:
        pass


async def record_story_event_seen_safe(
    db_path: str, user_id: str, profile_id: int, event_id: str
) -> None:
    """Persists a played once-only story event ID without interrupting the chat response."""
    try:
        from galgame2voice.services.chat_pipelines.context_builder import record_story_event_seen

        async with get_db(db_path) as conn:
            await record_story_event_seen(conn, user_id, profile_id, event_id)
    except Exception as exc:
        logger.warning("Background story event persistence failed: %s", exc)


async def extract_memory_safe(
    memory_service: MemoryService,
    user_id: str,
    profile_id: int | None,
    message_text: str,
    message_id: int,
) -> None:
    """Background memory fact extraction that never raises."""
    try:
        await memory_service.process_user_message(
            user_id=user_id,
            character_id=profile_id,
            message_text=message_text,
            source_message_id=message_id,
        )
    except Exception as mem_err:
        logger.warning("Memory fact extraction failed: %s", mem_err)


def on_turn_kept(
    *,
    bg_tasks: set[asyncio.Task[Any]],
    db_path: str,
    extract_memory_coro: Any,
    user_id: str,
    profile_id: int,
    pending_once_story_event: tuple[str, int, str] | None,
) -> None:
    """Schedules background memory extraction and once-only story event persistence."""
    spawn_background(bg_tasks, extract_memory_coro)
    if pending_once_story_event is not None:
        ev_uid, ev_pid, ev_id = pending_once_story_event
        from galgame2voice.services.chat_pipelines.context_builder import _record_story_event_in_memory

        _record_story_event_in_memory(ev_uid, ev_pid, ev_id)
        spawn_background(bg_tasks, record_story_event_seen_safe(db_path, ev_uid, ev_pid, ev_id))


async def resolve_adapter_triple(
    res: tuple[BaseLLMAdapter, str, str | None],
    conn: aiosqlite.Connection,
    provider_id: str | None = None,
) -> tuple[BaseLLMAdapter, str, str]:
    """Normalizes the adapter-factory result into (adapter, model, provider_id)."""
    if isinstance(res, (tuple, list)) and len(res) >= 3:
        return res[0], res[1], res[2] or "custom"
    adapter, model_name = res[0], res[1]
    active_p = await crud.get_active_provider_raw(conn)
    actual_provider_id = (
        provider_id
        or getattr(adapter, "provider_type", None)
        or (active_p.id if active_p else "custom")
    )
    return adapter, model_name, actual_provider_id


async def resolve_adapter_and_messages(
    *,
    conn: aiosqlite.Connection,
    session_id: str,
    prompt: str,
    get_active_llm_adapter_fn: Any,
    default_get_active_llm_adapter: Any,
    prepare_messages_fn: Any,
    character_name: str | None = None,
    provider_id: str | None = None,
    system_prompt: str | None = None,
    max_context: int | None = None,
    active_prof: Any | None = None,
    session: Any | None = None,
    outfit: str | None = None,
) -> tuple[BaseLLMAdapter, str, str, list[Any]]:
    """Resolves active LLM adapter, model name, provider ID, and prepared chat messages."""
    db_settings: Any | None = None
    if getattr(get_active_llm_adapter_fn, "__func__", None) is default_get_active_llm_adapter:
        db_settings = await crud.get_settings_raw(conn)
        res = await get_active_llm_adapter_fn(
            conn=conn, provider_id=provider_id, db_settings=db_settings
        )
    else:
        res = await get_active_llm_adapter_fn(conn=conn, provider_id=provider_id)
    adapter, model_name, actual_provider_id = await resolve_adapter_triple(
        res, conn, provider_id
    )
    messages = await prepare_messages_fn(
        conn,
        session_id,
        prompt,
        character_name,
        system_prompt_override=system_prompt,
        max_history_override=max_context,
        active_profile=active_prof,
        session=session,
        outfit=outfit,
        db_settings=db_settings,
    )
    return adapter, model_name, actual_provider_id, messages


def build_existing_reply_event(existing_reply: Any) -> dict[str, Any]:
    """Builds the SSE done event for an already-persisted retry reply."""
    return {
        "event": "done",
        "data": {
            "truncated": False,
            "chinese": existing_reply.content_chinese,
            "japanese": existing_reply.content_japanese,
            "lines": existing_reply.lines,
            "reply_format": "lines" if existing_reply.lines is not None else "unknown",
            "audio_url": existing_reply.audio_url,
            "total_audio_url": existing_reply.audio_url,
            "chunks": [],
            "message_id": existing_reply.id,
        },
    }


def build_stream_coordinator(
    *,
    adapter: BaseLLMAdapter,
    messages: Any,
    model_name: str,
    actual_provider_id: str,
    session_id: str,
    prompt: str,
    user_msg: Any,
    user_id: str,
    profile_id: int | None,
    active_prof: Any | None,
    tts_service: Any,
    db_path: str,
    metrics_collector: Any,
    affection_service: Any,
    concat_wav_fn: Any,
    cancel_event: asyncio.Event | None,
    tts_options: dict[str, Any] | None,
    ai_adaptive_voice: bool,
    temperature: float | None,
    top_p: float | None,
    max_tokens: int | None,
    frequency_penalty: float | None,
    presence_penalty: float | None,
    t_start: float,
    reasoning_effort: str | None,
    character_name: str | None,
    on_turn_kept_fn: Any,
    on_voice_tail: Any,
) -> StreamCoordinator:
    """Constructs a configured StreamCoordinator for a chat turn."""
    pending_once_story_event = getattr(messages, "pending_once_story_event", None)
    return StreamCoordinator(
        adapter=adapter,
        messages=messages,
        model_name=model_name,
        actual_provider_id=actual_provider_id,
        session_id=session_id,
        prompt=prompt,
        user_msg=user_msg,
        user_id=user_id,
        profile_id=profile_id,
        active_prof=active_prof,
        tts_service=tts_service,
        db_path=db_path,
        metrics_collector=metrics_collector,
        affection_service=affection_service,
        concat_wav_fn=concat_wav_fn,
        cancel_event=cancel_event,
        tts_options=tts_options,
        ai_adaptive_voice=ai_adaptive_voice,
        temperature=temperature,
        top_p=top_p,
        max_tokens=max_tokens,
        frequency_penalty=frequency_penalty,
        presence_penalty=presence_penalty,
        t_start=t_start,
        reasoning_effort=reasoning_effort if reasoning_effort is not None else configured_reasoning_effort(adapter),
        character_name=character_name or (active_prof.name if active_prof else None),
        acting_menu=getattr(messages, "menu", None),
        story_event=getattr(messages, "story_event", None),
        behavior_config=getattr(messages, "behavior_config", None),
        on_turn_kept=lambda: on_turn_kept_fn(
            user_id=user_id,
            profile_id=profile_id,
            prompt=prompt,
            user_msg_id=getattr(user_msg, "id", 0),
            pending_once_story_event=pending_once_story_event,
        ),
        on_voice_tail=on_voice_tail,
    )


async def get_active_llm_adapter(
    db_path: str,
    conn: aiosqlite.Connection | None = None,
    provider_id: str | None = None,
    db_settings: Any | None = None,
    get_llm_adapter_fn: Any = get_llm_adapter,
) -> tuple[BaseLLMAdapter, str, str]:
    """Loads the configured or requested LLM adapter, target chat model, and resolved provider ID from DB."""
    async def _fetch(active_conn: aiosqlite.Connection) -> tuple[BaseLLMAdapter, str, str]:
        settings = db_settings if db_settings is not None else await crud.get_settings_raw(active_conn)
        allow_private = bool(getattr(settings, "allow_private_llm_endpoints", False))
        if provider_id:
            provider = await crud.get_provider_raw(active_conn, provider_id)
            if provider is None:
                raise ConfigurationSelectionError(
                    "指定的模型配置已不存在，请在「设置中心 → 对话模型」重新选择并启用模型。",
                    error_code="PROVIDER_NOT_FOUND",
                )
        else:
            provider = await crud.get_active_provider_raw(active_conn)

        openai_default = PROVIDER_PRESETS["openai"]["default_chat_model"]
        if provider:
            adapter = get_llm_adapter_fn(provider, allow_private=allow_private)
            chat_model = clean_model_name(provider.chat_model)
            if not chat_model:
                preset = get_provider_preset(provider.id)
                chat_model = (
                    (preset.get("default_chat_model") if preset else None)
                    or getattr(adapter, "default_model", None)
                    or openai_default
                )
            return adapter, chat_model, provider.id

        adapter = get_llm_adapter_fn("openai", allow_private=allow_private)
        return adapter, openai_default, "openai"

    if conn is not None:
        return await _fetch(conn)

    async with get_db(db_path) as local_conn:
        return await _fetch(local_conn)


def resolve_ai_adaptive_voice(
    ai_adaptive_voice: bool | None,
    tts_options: dict[str, Any] | None,
) -> bool:
    """Resolves whether AI adaptive voice prosody is enabled."""
    if ai_adaptive_voice is not None:
        return bool(ai_adaptive_voice)
    opts_map = tts_options or {}
    return bool(opts_map.get("ai_adaptive_voice", opts_map.get("aiAdaptiveVoice", True)))


async def resolve_voice_profile(
    conn: aiosqlite.Connection,
    voice_profile_id: int | None,
    tts_options: dict[str, Any] | None,
    sess_obj: Any | None,
    character_name: str | None,
) -> Any | None:
    """Explicit ID/name selectors precede a session binding and global default."""
    name = character_name.strip() if character_name else None
    target_profile_id = voice_profile_id
    if target_profile_id is None:
        target_profile_id = (tts_options or {}).get("voice_profile_id")
    if target_profile_id is None and not name:
        target_profile_id = getattr(sess_obj, "voice_profile_id", None)
    try:
        profile = await select_voice_profile(conn, target_profile_id, name)
    except AmbiguousProfileName as exc:
        raise ConfigurationSelectionError(str(exc), error_code="VOICE_PROFILE_AMBIGUOUS", status_code=409) from exc
    if profile is None and (target_profile_id is not None or name):
        raise ConfigurationSelectionError(
            "所选音色已不存在，请在「设置中心 → 角色与会话」重新选择音色。",
            error_code="VOICE_PROFILE_NOT_FOUND",
        )
    return profile


async def init_turn_session_and_message(
    conn: aiosqlite.Connection,
    session_id: str,
    prompt: str,
    voice_profile_id: int | None,
    tts_options: dict[str, Any] | None,
    character_name: str | None,
    require_existing_session: bool = False,
    resend: bool = False,
) -> tuple[Any, Any, Any | None, str, int | None]:
    """Atomically initializes session, records user message, and resolves voice profile & user identifiers."""
    if require_existing_session and await crud.get_session(conn, session_id) is None:
        raise TurnUnavailableError("对话已被删除，请重新选择对话后再发送。")
    if await crud.deleted_session_ids(conn, session_id):
        raise TurnUnavailableError("这个对话已经删除了，请刷新页面后新建对话。")
    sess_obj = await crud.get_or_create_session(conn, session_id)
    last = await crud.get_recent_messages(conn, session_id, limit=1) if resend else []
    if last and last[0].role == "user" and last[0].content_chinese == prompt:
        user_msg = last[0]
    else:
        user_msg = await crud.add_message(conn, MessageCreate(
            session_id=session_id,
            role="user",
            content_chinese=prompt,
            content_japanese="",
            audio_url="",
            latency_ms=0,
        ))

    active_prof = await resolve_voice_profile(
        conn, voice_profile_id, tts_options, sess_obj, character_name
    )

    user_id = sess_obj.user_id if sess_obj and sess_obj.user_id else "default_user"
    profile_id = active_prof.id if active_prof else None
    return sess_obj, user_msg, active_prof, user_id, profile_id
