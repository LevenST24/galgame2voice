"""
Stream Coordinator for Galgame2Voice Chat Pipeline.
Encapsulates real-time LLM streaming, token/sentence parsing, TTS synthesis dispatch,
SSE event pumping, WAV concatenation, and transactional message persistence.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from pathlib import Path
from typing import Any, AsyncGenerator, Callable, Mapping, Sequence

from galgame2voice.adapters.base import configured_reasoning_effort
from galgame2voice.services.affection_service import AffectionService
from galgame2voice.services.builtin_characters import is_text_only_profile
from galgame2voice.services.character_behavior import GENERIC_DEFAULT_BEHAVIOR
from galgame2voice.services.metrics_collector import MetricsCollector
from galgame2voice.services.tts_service import TtsService
from galgame2voice.utils.logger import describe_database_write_error, sanitize_error_detail

from .acting_menu import get_recent_pose, sanitize_act
from .audio_concat import concat_audio_chunks, concat_wav_files
from .llm_pipeline import LlmStreamPipeline
from .stream_affection import TurnAffectionSettler
from .stream_finalizer import (
    SseKeepAlive,
    _StreamRun,
    build_final_tts_params,
    clean_audio_chunks,
    effective_partial_text,
    finalize_early_exit,
    finalize_success,
    finish_teardown,
    hold_kept_reply_affection,
    resolve_turn_choices,
    settle_unsaved_turn,
    stopped_reply_complete,
    teardown_stream,
)
from .stream_lifecycle import _CANCEL_SENTINEL, _SENTINEL, watch_cancel
from .stream_turn_store import TurnReplyStore
from .stream_workers import (
    REPLY_PROGRESS_MIN_INTERVAL_SECONDS,
    adopt_reply_generation,
    attach_chunk_result,
    bind_fallback_chunks,
    emit_line_audio_locked,
    line_audio_state,
    note_reply_progress,
    note_voice_tail,
    plan_line_tts_jobs,
    publish_fallback_line,
    publish_line,
    queue_lines,
    queue_sentences,
    run_llm_producer,
    run_tts_worker,
    settle_chunk,
    try_emit_line_audio,
)
from .text_pipeline import TextSegmentationPipeline
from .tts_pipeline import TtsStreamPipeline
from .turn_persistence import TurnUnavailableError
from .voice_language import speaks_chinese

logger = logging.getLogger("galgame2voice.services.chat_pipelines.stream_coordinator")

__all__ = [
    "REPLY_PROGRESS_MIN_INTERVAL_SECONDS",
    "SseKeepAlive",
    "StreamCoordinator",
    "_StreamRun",
]


class StreamCoordinator:
    """
    Coordinates end-to-end streaming dialogue execution:
      - Worker and producer tasks (LLM token streaming & TTS synthesis)
      - Event queue pumping (text, progress, audio_chunk, audio_chunk_error, done, error, SseKeepAlive)
      - Cancellation handling, timeout monitoring, and graceful task reaping
      - Multi-chunk WAV concatenation and atomic DB message persistence
    """

    def __init__(
        self,
        *,
        adapter: Any,
        messages: list[Any],
        model_name: str,
        actual_provider_id: str,
        session_id: str,
        prompt: str,
        user_msg: Any | None = None,
        user_id: str = "default_user",
        profile_id: int | None = None,
        active_prof: Any | None = None,
        tts_service: TtsService,
        db_path: str,
        metrics_collector: MetricsCollector,
        affection_service: AffectionService,
        concat_wav_fn: Callable[..., bool] | None = None,
        cancel_event: asyncio.Event | None = None,
        tts_options: dict[str, Any] | None = None,
        ai_adaptive_voice: bool = True,
        temperature: float | None = None,
        top_p: float | None = None,
        max_tokens: int | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        t_start: float | None = None,
        reply_format: str = "lines",
        reasoning_effort: str | None = None,
        character_name: str | None = None,
        acting_menu: dict | None = None,
        on_turn_kept: Callable[[], None] | None = None,
        on_voice_tail: Callable[[], None] | None = None,
        story_event: dict[str, Any] | None = None,
        behavior_config: Any | None = None,
    ) -> None:
        self.adapter = adapter
        self.messages = messages
        self.model_name = model_name
        self.actual_provider_id = actual_provider_id
        self.session_id = session_id
        self.prompt = prompt
        self.user_msg = user_msg
        self.user_id = user_id
        self.profile_id = profile_id
        self.active_prof = active_prof
        self.tts_disabled = is_text_only_profile(active_prof)
        self.chinese_voice = speaks_chinese(active_prof)
        # A second character who also speaks in this reply (see guest.py).
        self.guest = getattr(messages, "guest", None)
        self.tts_service = tts_service
        self.db_path = db_path
        self.metrics_collector = metrics_collector
        self.affection_service = affection_service
        self.concat_wav_fn = concat_wav_fn
        self.cancel_event = cancel_event
        self.tts_options = tts_options
        self.ai_adaptive_voice = ai_adaptive_voice
        self.temperature = temperature
        self.top_p = top_p
        self.max_tokens = max_tokens
        self.frequency_penalty = frequency_penalty
        self.presence_penalty = presence_penalty
        self.t_start = t_start if t_start is not None else time.perf_counter()
        self.reasoning_effort = reasoning_effort
        if self.reasoning_effort is None:
            self.reasoning_effort = configured_reasoning_effort(self.adapter)

        self.turn_store = TurnReplyStore(
            db_path=db_path,
            session_id=session_id,
            user_message_id=getattr(user_msg, "id", None),
            on_turn_kept=on_turn_kept,
        )
        self.acting_menu = acting_menu if acting_menu is not None else getattr(messages, "menu", None)
        # The declarative story event injected into this turn's prompt, reported on the completion done event.
        self.story_event = story_event if story_event is not None else getattr(messages, "story_event", None)
        self.on_voice_tail = on_voice_tail
        self.character_name = (
            character_name
            or getattr(self.active_prof, "name", None)
            or "Character"
        )
        self.behavior_config = (
            behavior_config
            if behavior_config is not None
            else getattr(messages, "behavior_config", None)
        )
        if self.behavior_config is None and self.active_prof is None and self.character_name == "Character":
            self.behavior_config = GENERIC_DEFAULT_BEHAVIOR
        self.affection = TurnAffectionSettler(
            affection_service=affection_service,
            user_id=user_id,
            character_id=profile_id,
            user_text=prompt,
            character_name=self.character_name,
            behavior_config=self.behavior_config,
        )

    @property
    def persisted_assistant(self) -> bool:
        return self.turn_store.saved

    @property
    def persisted_message_id(self) -> int | None:
        return self.turn_store.message_id

    def _concat_wav(
        self,
        chunk_paths: list[str | Path],
        output_path: str | Path,
        pause_duration: float = 0.0,
    ) -> bool:
        """Concatenates audio WAV files."""
        if self.concat_wav_fn is not None:
            return self.concat_wav_fn(chunk_paths, output_path, pause_duration)
        return concat_wav_files(chunk_paths, output_path, pause_duration)

    def __aiter__(self) -> AsyncGenerator[dict[str, Any], None]:
        return self.stream()

    def _init_stream_run(self) -> _StreamRun:
        """Initializes a new per-stream context object holding state, pipelines, and queues."""
        stream_gen_id = f"chat_{uuid.uuid4().hex[:8]}"
        text_pipe = TextSegmentationPipeline(speaker_name=self.character_name, chinese_voice=self.chinese_voice, guest=self.guest)
        tts_pipe = TtsStreamPipeline(self.tts_service, stream_gen_id)
        llm_pipe = LlmStreamPipeline(
            self.adapter,
            self.messages,
            self.model_name,
            cancel_event=self.cancel_event,
            temperature=self.temperature,
            top_p=self.top_p,
            max_tokens=self.max_tokens,
            frequency_penalty=self.frequency_penalty,
            presence_penalty=self.presence_penalty,
            reasoning_effort=self.reasoning_effort,
        )
        return _StreamRun(
            t_start=self.t_start,
            session_id=str(self.session_id),
            stream_gen_id=stream_gen_id,
            text_pipe=text_pipe,
            tts_pipe=tts_pipe,
            llm_pipe=llm_pipe,
            cancel_event=self.cancel_event,
        )

    def _start_subtasks(self, run: _StreamRun) -> None:
        """Starts background producer, consumer, and cancel monitor tasks."""
        run.producer_task = asyncio.create_task(self._llm_producer(run))
        run.worker_task = asyncio.create_task(self._tts_worker(run))
        if run.cancel_event:
            run.cancel_monitor = asyncio.create_task(watch_cancel(run))

    async def _put_with_cancel(
        self,
        queue: asyncio.Queue,
        item: Any,
        cancel_event: asyncio.Event | None = None,
        shutdown_event: asyncio.Event | None = None,
    ) -> bool:
        """Puts an item into a bounded queue with ultra-low latency while remaining responsive to cancel_event."""
        ce = cancel_event if cancel_event is not None else self.cancel_event
        if (ce and ce.is_set()) or (shutdown_event and shutdown_event.is_set()):
            return False
        try:
            # Fast path: non-blocking enqueue without coroutine suspension
            queue.put_nowait(item)
            return True
        except asyncio.QueueFull:
            # Queue at capacity; fall back to short polling loop responsive to cancel_event
            pass
        while True:
            if (ce and ce.is_set()) or (shutdown_event and shutdown_event.is_set()):
                return False
            try:
                await asyncio.wait_for(queue.put(item), timeout=0.1)
                return True
            except asyncio.TimeoutError:
                # Slot wait timed out; re-evaluate cancel_event before retrying
                continue

    async def _tts_worker(self, run: _StreamRun) -> None:
        await run_tts_worker(self, run)

    def _attach_chunk_result(self, run: _StreamRun, chunk_index: int, line: int) -> None:
        attach_chunk_result(run, chunk_index, line)

    def _settle_chunk(
        self,
        run: _StreamRun,
        chunk_index: int,
        *,
        chunk: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> int | None:
        return settle_chunk(run, chunk_index, chunk=chunk, error=error)

    @staticmethod
    def _line_audio_state(run: _StreamRun, index: int) -> dict[str, Any]:
        return line_audio_state(run, index)

    async def _try_emit_line_audio(self, run: _StreamRun) -> None:
        await try_emit_line_audio(self, run)

    async def _emit_line_audio_locked(self, run: _StreamRun) -> None:
        await emit_line_audio_locked(self, run)

    async def _publish_line(self, run: _StreamRun, line: dict[str, Any]) -> bool:
        return await publish_line(self, run, line, sanitize_act_fn=sanitize_act)

    async def _publish_fallback_line(
        self, run: _StreamRun, zh: str, ja: str, emotion: str | None,
    ) -> bool:
        return await publish_fallback_line(self, run, zh, ja, emotion)

    async def _bind_fallback_chunks(self, run: _StreamRun) -> None:
        await bind_fallback_chunks(self, run)

    async def _adopt_reply_generation(self, run: _StreamRun, *, has_reply: bool = False) -> None:
        await adopt_reply_generation(run, has_reply=has_reply)

    @staticmethod
    def _plan_line_tts_jobs(
        run: _StreamRun,
        raw_ja: str,
        chinese: bool = False,
    ) -> tuple[list[tuple[str, bool, str | None]], bool]:
        return plan_line_tts_jobs(run, raw_ja, chinese=chinese)

    async def _queue_lines(self, run: _StreamRun) -> None:
        await queue_lines(self, run)

    async def _queue_sentences(
        self,
        run: _StreamRun,
        chunks: list[str],
        *,
        raw_chinese: str | None = None,
    ) -> None:
        await queue_sentences(self, run, chunks, raw_chinese=raw_chinese)

    def _note_reply_progress(self, run: _StreamRun, stage: str) -> None:
        note_reply_progress(run, stage, min_interval_seconds=REPLY_PROGRESS_MIN_INTERVAL_SECONDS)

    async def _note_voice_tail(self, run: _StreamRun) -> None:
        await note_voice_tail(self, run)

    async def _llm_producer(self, run: _StreamRun) -> None:
        await run_llm_producer(self, run)

    async def _pump_events(
        self,
        run: _StreamRun,
    ) -> AsyncGenerator[dict[str, Any] | SseKeepAlive, None]:
        """Event pump loop: responsive wait on event queue, keep-alive frames, and cancel event."""
        sentinels_received = 0
        last_event_time = time.monotonic()
        keep_alive_interval = 5.0
        cancel_event = run.cancel_event
        event_queue = run.event_queue
        get_task: asyncio.Task[Any] | None = None
        cancel_wait_task: asyncio.Task[Any] | None = None

        try:
            while sentinels_received < 2:
                if cancel_event and cancel_event.is_set():
                    break

                if get_task is not None and get_task.done():
                    finished_get = get_task
                    get_task = None
                    if finished_get.cancelled():
                        continue
                    event = finished_get.result()
                    last_event_time = time.monotonic()
                else:
                    if get_task is None:
                        try:
                            event = event_queue.get_nowait()
                            last_event_time = time.monotonic()
                        except asyncio.QueueEmpty:
                            get_task = asyncio.create_task(event_queue.get())
                    if get_task is not None:
                        if cancel_event is not None and cancel_wait_task is None:
                            cancel_wait_task = asyncio.create_task(cancel_event.wait())
                        wait_set = {get_task}
                        if cancel_wait_task is not None:
                            wait_set.add(cancel_wait_task)

                        remaining = max(0.0, keep_alive_interval - (time.monotonic() - last_event_time))
                        done, _ = await asyncio.wait(
                            wait_set,
                            timeout=min(0.5, remaining),
                            return_when=asyncio.FIRST_COMPLETED,
                        )

                        if cancel_event and cancel_event.is_set():
                            break

                        if get_task in done:
                            finished_get = get_task
                            get_task = None
                            if finished_get.cancelled():
                                continue
                            event = finished_get.result()
                            last_event_time = time.monotonic()
                        else:
                            now = time.monotonic()
                            if now - last_event_time >= keep_alive_interval:
                                yield SseKeepAlive()
                                last_event_time = now
                            continue

                if event is _CANCEL_SENTINEL or (cancel_event and cancel_event.is_set()):
                    break

                if event is _SENTINEL:
                    sentinels_received += 1
                    continue

                if isinstance(event, dict) and ("_generation" in event or "_history" in event):
                    generation = event.pop("_generation", None)
                    history = event.pop("_history", False)
                    if generation is not None and generation < run.obsolete_before:
                        continue
                    if history and event.get("event") == "line":
                        run.announced_lines.append(event["data"])

                if (
                    isinstance(event, dict)
                    and event.get("event") == "progress"
                    and isinstance(event.get("data"), dict)
                    and event["data"].get("stage") == "voice"
                    and self.on_voice_tail is not None
                ):
                    self.on_voice_tail()

                yield event
                if event.get("event") == "error":
                    run.error_seen = True
                    break
        finally:
            # A disconnected consumer can cancel us while waiting. Neither
            # queue.get nor Event.wait may outlive the stream in that case.
            pending_waiters = [w for w in (get_task, cancel_wait_task) if w is not None]
            for waiter in pending_waiters:
                if not waiter.done():
                    waiter.cancel()
            if pending_waiters:
                await asyncio.gather(*pending_waiters, return_exceptions=True)

    def _effective_partial_text(self, run: _StreamRun) -> tuple[str, str]:
        return effective_partial_text(run, character_name=getattr(self, "character_name", None))

    @staticmethod
    def _stopped_reply_complete(run: _StreamRun) -> bool:
        return stopped_reply_complete(run)

    def _hold_kept_reply_affection(self, policy: Mapping[str, Any]) -> None:
        hold_kept_reply_affection(self, policy)

    async def _finalize_early_exit(
        self,
        run: _StreamRun,
        error_seen: bool,
    ) -> AsyncGenerator[dict[str, Any], None]:
        async for event in finalize_early_exit(self, run, error_seen):
            yield event

    async def _concat_audio_chunks(self, audio_chunks: list[dict[str, Any]]) -> str:
        """Concatenates chunk WAVs into a master WAV file in a worker thread."""
        return await concat_audio_chunks(
            audio_chunks,
            audio_dir=self.tts_service.audio_dir,
            concat_fn=self._concat_wav,
        )

    @staticmethod
    def _clean_audio_chunks(
        audio_chunks: Sequence[Mapping[str, Any]], *, include_line: bool = False,
    ) -> list[dict[str, Any]]:
        """Cleans local_path from audio_chunks before emitting to frontend."""
        return clean_audio_chunks(audio_chunks, include_line=include_line)

    @staticmethod
    def _build_final_tts_params(parser: Any, ai_adaptive_voice: Any) -> dict[str, Any] | None:
        """Constructs final TTS parameter payload from parser attributes if available."""
        return build_final_tts_params(parser, bool(ai_adaptive_voice))

    def _resolve_turn_choices(
        self,
        parser: Any,
        *,
        has_meaningful_content: bool,
        truncated: bool,
    ) -> list[str]:
        return resolve_turn_choices(
            parser,
            story_event=self.story_event,
            has_meaningful_content=has_meaningful_content,
            truncated=truncated,
        )

    async def _finalize_success(
        self,
        run: _StreamRun,
    ) -> AsyncGenerator[dict[str, Any], None]:
        async for event in finalize_success(self, run):
            yield event

    async def _teardown(self, run: _StreamRun) -> None:
        await teardown_stream(self, run)

    async def _finish_teardown(self, run: _StreamRun) -> None:
        await finish_teardown(self, run)

    async def _settle_unsaved_turn(self, run: _StreamRun) -> None:
        await settle_unsaved_turn(self, run)

    async def stream(self) -> AsyncGenerator[dict[str, Any], None]:
        """
        Asynchronously streams bilingual SSE event dictionaries:
          - text: incremental Chinese delta tokens
          - audio_chunk: synthesized sentence audio URL and index
          - audio_chunk_error: sentence synthesis error notification
          - done: final complete text, affection update, telemetry and master audio
          - error: top-level error detail if an exception occurs
        """
        if self.cancel_event and self.cancel_event.is_set():
            logger.info("Stream chat cancelled before starting for session %s", self.session_id)
            return

        run = self.run = self._init_stream_run()

        try:
            user_msg_id = getattr(self.user_msg, "id", None)
            if user_msg_id is not None:
                yield {
                    "event": "turn_started",
                    "data": {
                        "session_id": self.session_id,
                        "user_message_id": user_msg_id,
                    },
                }
            run.initial_pose = await get_recent_pose(self.db_path, self.session_id)
            run.current_pose = run.initial_pose
            self._start_subtasks(run)

            async for event in self._pump_events(run):
                if run.cancel_event and run.cancel_event.is_set():
                    break
                yield event

            if run.held_error is not None and not run.error_seen and not (
                run.cancel_event and run.cancel_event.is_set()
            ):
                tasks = [t for t in (run.producer_task, run.worker_task) if t is not None]
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                run.error_seen = True
                yield run.held_error

            if run.error_seen or (run.cancel_event and run.cancel_event.is_set()):
                async for event in self._finalize_early_exit(run, error_seen=run.error_seen):
                    yield event
                return

            # Ensure both tasks are fully finished before touching shared state.
            tasks = [t for t in (run.producer_task, run.worker_task) if t is not None]
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

            if run.cancel_event and run.cancel_event.is_set():
                async for event in self._finalize_early_exit(run, error_seen=False):
                    yield event
                return

            async for event in self._finalize_success(run):
                yield event

        except TurnUnavailableError as exc:
            logger.info("Discarded reply for deleted or cleared session %s", self.session_id)
            if not run.error_seen and not (run.cancel_event and run.cancel_event.is_set()):
                yield {"event": "error", "data": {"error": str(exc), "error_code": "turn_unavailable"}}
        except Exception as exc:
            logger.error("Error in stream_chat pipeline: %s", exc, exc_info=True)
            safe_err = describe_database_write_error(exc) or sanitize_error_detail(exc)
            if run.error_seen or (run.cancel_event and run.cancel_event.is_set()):
                return
            yield {
                "event": "error",
                "data": {"error": safe_err or "Chat service stream pipeline error"}
            }
        finally:
            await self._teardown(run)
