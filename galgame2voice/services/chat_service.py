"""
Chat Service and Streaming Bilingual Pipeline for galgame2voice.
Coordinates LLM streaming, incremental JSON bilingual parsing,
sentence boundary splitting, and low-latency TTS audio generation.

Pipeline hardening (v2.1):
  - Producer/worker tasks are ALWAYS reaped in a finally block (no orphan tasks
    leaking the inference lock after an SSE client disconnects).
  - TTS sentence failures emit an `audio_chunk_error` SSE event instead of
    being silently swallowed, so the frontend can skip that sentence and keep
    playing the rest.
  - The event pump waits on the queue in 0.5s cancel-responsive slices and emits
    a keep-alive comment frame after 5.0s of queue silence (no 50ms busy-poll).
  - WAV concatenation runs in a worker thread so the event loop never freezes.
  - Memory fact extraction runs in a true background task, off the TTFT path.
"""

import asyncio
import logging
from pathlib import Path
import time
from typing import Any, AsyncGenerator, Callable

import aiosqlite
from anyio import CancelScope

from galgame2voice.adapters.base import ChatMessage, BaseLLMAdapter
from galgame2voice.adapters.registry import get_llm_adapter
from galgame2voice.database import crud
from galgame2voice.database.session import get_database_path, get_db, immediate_transaction
from galgame2voice.services.tts_service import TtsService
from galgame2voice.services.session_manager import SessionManager
from galgame2voice.services.memory_service import MemoryService
from galgame2voice.services.affection_service import AffectionService
from galgame2voice.services.metrics_collector import get_metrics_collector, MetricsCollector
from galgame2voice.services.chat_turn_setup import (
    build_existing_reply_event,
    build_stream_coordinator,
    extract_memory_safe,
    get_active_llm_adapter,
    init_turn_session_and_message,
    on_turn_kept,
    record_story_event_seen_safe,
    resolve_adapter_and_messages,
    resolve_adapter_triple,
    resolve_ai_adaptive_voice,
    resolve_voice_profile,
    spawn_background,
)
from galgame2voice.utils.async_tasks import drain_background_tasks
from galgame2voice.utils.logger import describe_database_write_error, sanitize_error_detail
from galgame2voice.utils.text_splitter import split_japanese_sentences
from galgame2voice.utils.error_diagnostics import (
    ConfigurationSelectionError,
    chat_error_payload,
)

from galgame2voice.services.emotion_classifier import (
    EMOTION_KEYWORDS,
    VALID_EMOTIONS,
    EMOTION_NAME_MAP,
    classify_emotion,
)
from galgame2voice.utils.prosody import (
    DYNAMIC_SPEED_MIN,
    DYNAMIC_SPEED_MAX,
    DYNAMIC_TEMP_MIN,
    DYNAMIC_TEMP_MAX,
    clamp_dynamic_speed,
    clamp_dynamic_temperature,
)
from galgame2voice.services.streaming_parser import StreamingBilingualParser
from galgame2voice.services.chat_pipelines.stream_coordinator import SseKeepAlive, StreamCoordinator
from galgame2voice.services.chat_pipelines.stream_turn_store import TurnReplyStore
from galgame2voice.services.chat_pipelines.context_builder import build_chat_context
from galgame2voice.services.chat_pipelines.turn_persistence import TurnUnavailableError
from galgame2voice.services.chat_pipelines.turn_ownership import serialize_stream_turn
from galgame2voice.utils.audio_concat import concat_wav_files

logger = logging.getLogger("galgame2voice.services.chat_service")


# ============================================================================
# Chat Service (End-to-End Coordination)
# ============================================================================

class ChatService:
    """
    Coordinates multi-turn dialogue, LLM adapter streaming, incremental bilingual
    parsing, and low-latency sentence-by-sentence TTS audio generation.
    """

    def __init__(
        self,
        tts_service: TtsService | None = None,
        db_path: str | Path | None = None,
        metrics_collector: MetricsCollector | None = None,
    ):
        self.db_path = str(db_path or get_database_path())
        self.tts_service = tts_service or TtsService(db_path=self.db_path)
        self.session_manager = SessionManager(db_path=self.db_path)
        self.memory_service = MemoryService(db_path=self.db_path)
        self.affection_service = AffectionService(db_path=self.db_path)
        self.metrics_collector = metrics_collector or get_metrics_collector(db_path=self.db_path)
        # Strong references for fire-and-forget background tasks (prevent GC mid-flight).
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def _on_turn_kept(
        self, *, user_id: str, profile_id: int, prompt: str, user_msg_id: int,
        pending_once_story_event: tuple[str, int, str] | None,
    ) -> None:
        on_turn_kept(
            bg_tasks=self._bg_tasks, db_path=self.db_path,
            extract_memory_coro=self._extract_memory_safe(user_id, profile_id, prompt, user_msg_id),
            user_id=user_id, profile_id=profile_id, pending_once_story_event=pending_once_story_event,
        )

    async def _record_story_event_seen_safe(self, user_id: str, profile_id: int, event_id: str) -> None:
        """Persists a played once-only story event ID without interrupting the chat response."""
        await record_story_event_seen_safe(self.db_path, user_id, profile_id, event_id)

    def _spawn_background(self, coro: Any) -> None:
        """Runs a coroutine in the background with strong ref + error logging."""
        spawn_background(self._bg_tasks, coro)

    async def aclose(self) -> None:
        """Waits for pending background tasks (memory extraction, etc.) to finish."""
        await drain_background_tasks(self._bg_tasks, timeout=3.0)

    async def _extract_memory_safe(
        self, user_id: str, profile_id: int | None, message_text: str, message_id: int
    ) -> None:
        """Background memory fact extraction that never raises."""
        await extract_memory_safe(self.memory_service, user_id, profile_id, message_text, message_id)

    async def _resolve_adapter_triple(
        self,
        res: tuple[BaseLLMAdapter, str, str | None],
        conn: aiosqlite.Connection,
        provider_id: str | None = None,
    ) -> tuple[BaseLLMAdapter, str, str]:
        """Normalizes the adapter-factory result into (adapter, model, provider_id)."""
        return await resolve_adapter_triple(res, conn, provider_id)

    async def _resolve_adapter_and_messages(
        self, conn: aiosqlite.Connection, session_id: str, prompt: str,
        character_name: str | None = None, provider_id: str | None = None,
        system_prompt: str | None = None, max_context: int | None = None,
        active_prof: Any | None = None, session: Any | None = None, outfit: str | None = None,
    ) -> tuple[BaseLLMAdapter, str, str, list[ChatMessage]]:
        """Resolves active LLM adapter, model name, provider ID, and prepared chat messages."""
        return await resolve_adapter_and_messages(
            conn=conn, session_id=session_id, prompt=prompt,
            get_active_llm_adapter_fn=self._get_active_llm_adapter,
            default_get_active_llm_adapter=_DEFAULT_GET_ACTIVE_LLM_ADAPTER,
            prepare_messages_fn=self._prepare_messages,
            character_name=character_name, provider_id=provider_id,
            system_prompt=system_prompt, max_context=max_context,
            active_prof=active_prof, session=session, outfit=outfit,
        )

    async def _get_active_llm_adapter(
        self,
        conn: aiosqlite.Connection | None = None,
        provider_id: str | None = None,
        db_settings: Any | None = None,
    ) -> tuple[BaseLLMAdapter, str, str]:
        """Loads the configured or requested LLM adapter, target chat model, and resolved provider ID from DB."""
        return await get_active_llm_adapter(
            self.db_path, conn=conn, provider_id=provider_id, db_settings=db_settings, get_llm_adapter_fn=get_llm_adapter,
        )

    async def _prepare_messages(
        self, conn: aiosqlite.Connection, session_id: str, user_prompt: str,
        character_name: str | None = None, system_prompt_override: str | None = None,
        max_history_override: int | None = None, active_profile: Any | None = None,
        session: Any | None = None, reply_format: str = "lines",
        outfit: str | None = None, db_settings: Any | None = None,
    ) -> list[ChatMessage]:
        """Constructs system prompt and conversation history messages for LLM."""
        return await build_chat_context(
            conn=conn, session_id=session_id, user_prompt=user_prompt,
            session_manager=self.session_manager, memory_service=self.memory_service,
            character_name=character_name, system_prompt_override=system_prompt_override,
            max_history_override=max_history_override, active_profile=active_profile,
            session=session, outfit=outfit, db_settings=db_settings,
        )

    def _concat_wav_files(self, chunk_paths: list[str | Path], output_path: str | Path, pause_duration: float = 0.0) -> bool:
        """Synchronous WAV concatenation — ALWAYS run via asyncio.to_thread()."""
        return concat_wav_files(chunk_paths, output_path, pause_duration)

    @staticmethod
    def _resolve_ai_adaptive_voice(
        ai_adaptive_voice: bool | None,
        tts_options: dict[str, Any] | None,
    ) -> bool:
        """Resolves whether AI adaptive voice prosody is enabled."""
        return resolve_ai_adaptive_voice(ai_adaptive_voice, tts_options)

    @staticmethod
    async def _resolve_voice_profile(
        conn: aiosqlite.Connection,
        voice_profile_id: int | None,
        tts_options: dict[str, Any] | None,
        sess_obj: Any | None,
        character_name: str | None,
    ) -> Any | None:
        """Explicit ID/name selectors precede a session binding and global default."""
        return await resolve_voice_profile(conn, voice_profile_id, tts_options, sess_obj, character_name)

    async def _init_turn_session_and_message(
        self, conn: aiosqlite.Connection, session_id: str, prompt: str,
        voice_profile_id: int | None, tts_options: dict[str, Any] | None,
        character_name: str | None, require_existing_session: bool = False, resend: bool = False,
    ) -> tuple[Any, Any, Any | None, str, int | None]:
        """Atomically initializes session, records user message, and resolves voice profile & user identifiers."""
        return await init_turn_session_and_message(
            conn, session_id, prompt, voice_profile_id, tts_options, character_name,
            require_existing_session=require_existing_session, resend=resend,
        )

    @serialize_stream_turn
    async def stream_chat(
        self,
        prompt: str,
        session_id: str = "default",
        character_name: str | None = None,
        provider_id: str | None = None,
        tts_options: dict[str, Any] | None = None,
        cancel_event: asyncio.Event | None = None,
        system_prompt: str | None = None,
        temperature: float | None = None,
        max_context: int | None = None,
        top_p: float | None = None,
        max_tokens: int | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        reasoning_effort: str | None = None,
        ai_adaptive_voice: bool | None = None,
        voice_profile_id: int | None = None,
        reply_format: str = "lines",
        outfit: str | None = None,
        retry_of_message_id: int | None = None,
        resend: bool = False,
        interrupt_voice_tail: bool = False,
        _require_existing_session: bool = False,
        _on_voice_tail: Callable[[], None] | None = None,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """
        Asynchronously streams bilingual SSE events:
          - text: incremental Chinese delta tokens
          - audio_chunk: synthesized sentence audio URL and index
          - audio_chunk_error: a sentence failed to synthesize (frontend skips it)
          - done: final complete Chinese/Japanese text and full audio URL
          - error: error detail if an exception occurs

        The pipeline producer/worker tasks are reaped by the coordinator's teardown
        finally block, even when the SSE consumer disconnects mid-stream.
        """
        adaptive_enabled = self._resolve_ai_adaptive_voice(ai_adaptive_voice, tts_options)

        t_start = time.perf_counter()

        if cancel_event and cancel_event.is_set():
            logger.info("Stream chat cancelled before starting for session %s", session_id)
            return

        coordinator: StreamCoordinator | None = None
        user_msg: Any | None = None

        try:
            existing_reply = None
            async with get_db(self.db_path) as conn:
                if retry_of_message_id is not None:
                    existing_reply = await crud.get_reply_for_user_message(
                        conn, session_id, retry_of_message_id
                    )
                if existing_reply is None:
                    async with immediate_transaction(conn):
                        (
                            sess_obj,
                            user_msg,
                            active_prof,
                            user_id,
                            profile_id,
                        ) = await self._init_turn_session_and_message(
                            conn, session_id, prompt, voice_profile_id, tts_options, character_name,
                            _require_existing_session, resend,
                        )

                    (
                        adapter,
                        model_name,
                        actual_provider_id,
                        messages,
                    ) = await self._resolve_adapter_and_messages(
                        conn=conn,
                        session_id=session_id,
                        prompt=prompt,
                        character_name=character_name,
                        provider_id=provider_id,
                        system_prompt=system_prompt,
                        max_context=max_context,
                        active_prof=active_prof,
                        session=sess_obj,
                        outfit=outfit,
                    )

            if existing_reply is not None:
                yield build_existing_reply_event(existing_reply)
                return

            coordinator = build_stream_coordinator(
                adapter=adapter, messages=messages, model_name=model_name,
                actual_provider_id=actual_provider_id, session_id=session_id,
                prompt=prompt, user_msg=user_msg, user_id=user_id,
                profile_id=profile_id, active_prof=active_prof,
                tts_service=self.tts_service, db_path=self.db_path,
                metrics_collector=self.metrics_collector, affection_service=self.affection_service,
                concat_wav_fn=self._concat_wav_files, cancel_event=cancel_event,
                tts_options=tts_options, ai_adaptive_voice=adaptive_enabled,
                temperature=temperature, top_p=top_p, max_tokens=max_tokens,
                frequency_penalty=frequency_penalty, presence_penalty=presence_penalty,
                t_start=t_start, reasoning_effort=reasoning_effort,
                character_name=character_name, on_turn_kept_fn=self._on_turn_kept,
                on_voice_tail=_on_voice_tail,
            )

            stream_iter = coordinator.stream()
            try:
                async for event in stream_iter:
                    yield event
            finally:
                await stream_iter.aclose()

        except ConfigurationSelectionError as exc:
            yield {"event": "error", "data": chat_error_payload(exc)}
        except TurnUnavailableError as exc:
            # Raised before the turn starts: the chat is gone and nothing was saved.
            yield {"event": "error", "data": {"error": str(exc), "error_code": "session_deleted"}}
        except Exception as exc:
            logger.error(
                "Error in stream_chat pipeline (session_id=%s, character=%s, provider=%s): %s",
                session_id,
                character_name,
                provider_id,
                exc,
                exc_info=True,
            )
            safe_err = describe_database_write_error(exc) or sanitize_error_detail(exc)
            yield {
                "event": "error",
                "data": {"error": safe_err or "Chat service stream pipeline error"}
            }
        finally:
            if coordinator is None and user_msg is not None:
                # The request scope may be cancelled; the prune still has to land.
                with CancelScope(shield=True):
                    await TurnReplyStore(
                        db_path=self.db_path,
                        session_id=session_id,
                        user_message_id=getattr(user_msg, "id", None),
                    ).withdraw_user_message()


_DEFAULT_GET_ACTIVE_LLM_ADAPTER = ChatService._get_active_llm_adapter


__all__ = [
    "StreamingBilingualParser",
    "ChatService",
    "SseKeepAlive",
    "split_japanese_sentences",
    "classify_emotion",
    "EMOTION_KEYWORDS",
    "VALID_EMOTIONS",
    "EMOTION_NAME_MAP",
    "DYNAMIC_SPEED_MIN",
    "DYNAMIC_SPEED_MAX",
    "DYNAMIC_TEMP_MIN",
    "DYNAMIC_TEMP_MAX",
    "clamp_dynamic_speed",
    "clamp_dynamic_temperature",
]
