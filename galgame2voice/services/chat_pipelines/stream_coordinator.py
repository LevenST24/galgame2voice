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
from anyio import CancelScope

from galgame2voice.adapters.base import (
    bind_stream_progress_hook,
    configured_reasoning_effort,
    reset_stream_progress_hook,
)
from galgame2voice.services.affection_service import AffectionService
from galgame2voice.services.emotion_classifier import classify_emotion, detect_emotion_cue
from galgame2voice.services.metrics_collector import MetricsCollector
from galgame2voice.services.tts_service import TtsService
from galgame2voice.utils.error_diagnostics import (
    EmptyReplyError,
    chat_error_payload,
)
from galgame2voice.utils.japanese_phonetics import is_chinese_voice_text
from galgame2voice.utils.logger import describe_database_write_error, sanitize_error_detail
from galgame2voice.utils.profiler import ChatTurnProfiler
from galgame2voice.utils.text_splitter import split_lead_voice_clauses

from .acting_menu import get_recent_pose, sanitize_act
from .audio_concat import concat_audio_chunks, concat_wav_files
from .line_builder import make_line
from .line_scanner import strip_speaker_label
from .llm_pipeline import LlmStreamPipeline
from .reply_contract import extract_reply_choices, normalize_reply_choices
from .stream_affection import TurnAffectionSettler
from .stream_lifecycle import (
    _CANCEL_SENTINEL,
    _SENTINEL,
    reap_pipeline_tasks,
    request_pipeline_stop,
    watch_cancel,
)
from .stream_persist_policy import (
    build_completion_done_event,
    decide_completion_policy,
    decide_early_exit_policy,
    decide_teardown_policy,
    decide_turn_message_action,
)
from .stream_snapshot import (
    build_early_done_event,
    build_final_tts_params,
    build_line_audio_event,
    clean_audio_chunks,
    new_line_audio_state,
)
from .text_pipeline import TextSegmentationPipeline
from .tts_pipeline import TtsStreamPipeline
from .stream_turn_store import TurnReplyStore
from .turn_persistence import TurnUnavailableError

logger = logging.getLogger("galgame2voice.services.chat_pipelines.stream_coordinator")

# Reasoning deltas can arrive many times a second. One frame per few seconds
# renews the client's 120s idle budget. The thinking text is not included.
REPLY_PROGRESS_MIN_INTERVAL_SECONDS = 5.0


class SseKeepAlive(dict):
    """W3C Server-Sent Events keep-alive comment frame (: keep-alive\n\n)."""

    def __init__(self) -> None:
        super().__init__({"event": ":keep-alive", "data": {}, "comment": ": keep-alive\n\n"})

    def __str__(self) -> str:
        return ": keep-alive\n\n"

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, str) and other == ": keep-alive\n\n":
            return True
        return super().__eq__(other)


class _StreamRun:
    """Holds per-stream runtime state, pipelines, task handles, and telemetry."""

    def __init__(
        self,
        *,
        t_start: float,
        session_id: str,
        stream_gen_id: str,
        text_pipe: TextSegmentationPipeline,
        tts_pipe: TtsStreamPipeline,
        llm_pipe: LlmStreamPipeline,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        self.t_start: float = t_start
        self.session_id: str = session_id
        self.stream_gen_id: str = stream_gen_id
        self.cancel_event: asyncio.Event | None = cancel_event
        self.shutdown_event = asyncio.Event()

        self.text_pipe: TextSegmentationPipeline = text_pipe
        self.parser = text_pipe.parser
        self.tts_pipe: TtsStreamPipeline = tts_pipe
        self.llm_pipe: LlmStreamPipeline = llm_pipe

        self.tts_queue: asyncio.Queue = asyncio.Queue(maxsize=200)
        self.event_queue: asyncio.Queue = asyncio.Queue(maxsize=200)

        self.producer_task: asyncio.Task | None = None
        self.worker_task: asyncio.Task | None = None
        self.cancel_monitor: asyncio.Task | None = None
        self.cancel_requested: set[asyncio.Task] = set()

        self.final_result: dict[str, Any] = {}
        self.audio_chunks: list[dict[str, Any]] = []
        self.lines: list[dict[str, Any]] = []
        self.initial_pose: str | None = None
        self.current_pose: str | None = None
        self.current_scene: str | None = None
        self.announced_lines: list[dict[str, Any]] = []
        # reply_generation of the lines in self.lines. An unmatched </think> bumps the parser
        # ahead of this; a later real reply then replaces these lines.
        self.line_generation: int = 0
        self.obsolete_before: int = 0
        self.fallback_speaker_checked_gen: int = -1
        self.line_audio_states: dict[int, dict[str, Any]] = {}
        self.line_audio_lock = asyncio.Lock()
        self.next_line_audio_index: int = 0
        self.chunk_counter: int = 0
        self.chunk_line_map: dict[int, int | None] = {}
        self.chunk_results: dict[int, dict[str, Any]] = {}
        self.lead_voice_queued: bool = False
        self.persisted_lines: list[dict[str, Any]] | None = None
        self.profiler: ChatTurnProfiler = ChatTurnProfiler(turn_id=str(session_id))

        self.ttft_ms: float = 0.0
        self.last_progress_at: float = float("-inf")
        self.tts_first_chunk_ms: float = 0.0
        self.tts_cached_chunks: int = 0
        self.tts_generated_chunks: int = 0
        self.error_seen: bool = False
        self.truncation_error: BaseException | None = None
        # The model finished the reply text; only its voice may still be pending.
        self.reply_complete: bool = False
        # A cut-short reply's error, sent once the voice of the lines already shown is settled.
        self.held_error: dict[str, Any] | None = None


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
        self.affection = TurnAffectionSettler(
            affection_service=affection_service,
            user_id=user_id,
            character_id=profile_id,
            user_text=prompt,
            character_name=self.character_name,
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
        text_pipe = TextSegmentationPipeline(speaker_name=self.character_name)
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
        """Background worker consuming text sentences from tts_queue and synthesizing audio chunks."""
        chunk_index = 0
        cancel_event = run.cancel_event
        tts_pipe = run.tts_pipe
        text_pipe = run.text_pipe
        tts_queue = run.tts_queue
        event_queue = run.event_queue
        try:
            while True:
                if cancel_event and cancel_event.is_set():
                    break
                item = await tts_queue.get()
                try:
                    if item is None:
                        break
                    text_lang = None
                    enqueued_at: float | None = None
                    if isinstance(item, dict):
                        line_item: dict[str, Any] | None = item
                        sentence = item["ja"]
                        item_gen = item.get("generation", 0)
                        text_lang = item.get("text_lang")
                        raw_enq = item.get("enqueued_at")
                        enqueued_at = float(raw_enq) if isinstance(raw_enq, (int, float)) else None
                    else:
                        line_item = None
                        if len(item) >= 4:
                            sentence, item_gen, text_lang, raw_enq = item[0], item[1], item[2], item[3]
                            enqueued_at = float(raw_enq) if isinstance(raw_enq, (int, float)) else None
                        else:
                            sentence, item_gen, text_lang = item
                    if item_gen < run.obsolete_before:
                        async with run.line_audio_lock:
                            self._settle_chunk(run, chunk_index)
                        chunk_index += 1
                        continue

                    if line_item is not None and "normalized_text" in line_item:
                        cleaned_sentence = line_item["normalized_text"]
                    else:
                        cleaned_sentence = tts_pipe.normalize_vocal_sentence(sentence)
                    if cleaned_sentence is None:
                        logger.debug("Skipping non-vocal sentence chunk: '%s'", sentence)
                        async with run.line_audio_lock:
                            self._settle_chunk(run, chunk_index)
                        await self._try_emit_line_audio(run)
                        chunk_index += 1
                        continue

                    if cancel_event and cancel_event.is_set():
                        break

                    chunk_opts = text_pipe.get_dynamic_tts_options(
                        base_options=self.tts_options,
                        adaptive_enabled=bool(self.ai_adaptive_voice),
                        sentence_text=sentence,
                        # Prosody follows the line being voiced, not the reply's lead emotion.
                        emotion_override=line_item["emotion"] if line_item is not None else None,
                    )
                    if line_item is not None:
                        chunk_opts["emotion"] = line_item["emotion"]
                    if text_lang:
                        chunk_opts["text_lang"] = text_lang
                    chunk_opts = tts_pipe.prepare_chunk_options(
                        chunk_opts,
                        self.active_prof,
                        chunk_index,
                        sentence,
                        normalized_text=cleaned_sentence,
                        is_lead_line=line_item.get("is_lead_line") if line_item is not None else None,
                    )
                    if not await self._put_with_cancel(event_queue, {
                        "event": "voice_job", "data": {"index": chunk_index, "status": "started"},
                    }, cancel_event, run.shutdown_event):
                        break
                    chunk_data, err_str = await tts_pipe.synthesize_chunk(
                        sentence=sentence,
                        chunk_index=chunk_index,
                        options=chunk_opts,
                        profiler=run.profiler,
                        enqueued_at=enqueued_at,
                    )
                    await self._put_with_cancel(event_queue, {
                        "event": "voice_job", "data": {"index": chunk_index, "status": "finished"},
                    }, cancel_event, run.shutdown_event)
                    if item_gen < run.obsolete_before:
                        async with run.line_audio_lock:
                            self._settle_chunk(run, chunk_index)
                        chunk_index += 1
                        continue
                    L = run.chunk_line_map.get(chunk_index)
                    if err_str:
                        await self._put_with_cancel(event_queue, {
                            "event": "audio_chunk_error",
                            "data": {
                                "index": chunk_index,
                                "sentence": sentence,
                                "error": err_str,
                                **({"line": L} if L is not None else {}),
                            },
                            "_generation": item_gen,
                        }, cancel_event, run.shutdown_event)
                    elif chunk_data:
                        if run.tts_first_chunk_ms == 0.0:
                            run.tts_first_chunk_ms = (time.perf_counter() - run.t_start) * 1000.0
                        if chunk_data["is_cached"]:
                            run.tts_cached_chunks += 1
                        else:
                            run.tts_generated_chunks += 1
                        run.audio_chunks.append(chunk_data)
                        emotion = line_item["emotion"] if line_item is not None else (
                            detect_emotion_cue(sentence) or chunk_opts.get("emotion") or text_pipe.current_emotion()
                        )
                        if L is not None:
                            chunk_data["line"] = L
                        payload: dict[str, Any] = {
                            "index": chunk_index,
                            "audio_url": chunk_data["audio_url"],
                            "sentence": sentence,
                            "emotion": emotion,
                        }
                        if L is not None:
                            payload["line"] = L
                        await self._put_with_cancel(event_queue, {
                            "event": "audio_chunk",
                            "data": payload,
                            "_generation": item_gen,
                        }, cancel_event, run.shutdown_event)
                    # Keep the chunk pending through event-queue backpressure:
                    # a producer must not enqueue line_audio ahead of audio_chunk.
                    # Share the line-audio lock with fallback binding so a chunk
                    # cannot settle between "not yet settled" and its line assignment.
                    async with run.line_audio_lock:
                        self._settle_chunk(
                            run, chunk_index, chunk=chunk_data,
                            error=err_str or ("TTS synthesis returned no audio" if not chunk_data else None),
                        )
                    await self._try_emit_line_audio(run)
                    chunk_index += 1
                finally:
                    tts_queue.task_done()
        except asyncio.CancelledError:
            logger.debug("TTS worker received CancelledError, exiting worker loop.")
        except Exception as exc:
            logger.exception("TTS worker failed")
            await self._put_with_cancel(event_queue, {
                "event": "error", "data": {"error": sanitize_error_detail(exc) or "TTS worker failed"},
            }, cancel_event, run.shutdown_event)
        finally:
            await self._put_with_cancel(event_queue, _SENTINEL, cancel_event, run.shutdown_event)

    def _attach_chunk_result(self, run: _StreamRun, chunk_index: int, line: int) -> None:
        result = run.chunk_results[chunk_index]
        state = self._line_audio_state(run, line)
        if result["error"]:
            state["errors"].append(result["error"])
        elif result["chunk"]:
            chunk = result["chunk"]
            state["chunks"].append({
                "index": chunk_index, "line": line,
                "audio_url": chunk["audio_url"], "sentence": chunk["sentence"],
            })

    def _settle_chunk(
        self, run: _StreamRun, chunk_index: int, *,
        chunk: dict[str, Any] | None = None, error: str | None = None,
    ) -> int | None:
        result = run.chunk_results[chunk_index]
        result.update(settled=True, chunk=chunk, error=error)
        line = run.chunk_line_map.get(chunk_index)
        if line is None:
            return None
        self._line_audio_state(run, line)["pending"] -= 1
        self._attach_chunk_result(run, chunk_index, line)
        return line

    @staticmethod
    def _line_audio_state(run: _StreamRun, index: int) -> dict[str, Any]:
        return run.line_audio_states.setdefault(index, new_line_audio_state(index))

    async def _try_emit_line_audio(self, run: _StreamRun) -> None:
        # Both producer and worker can settle a line. Hold the lock across the
        # queue await so neither task can advance the other's shared cursor.
        async with run.line_audio_lock:
            await self._emit_line_audio_locked(run)

    async def _emit_line_audio_locked(self, run: _StreamRun) -> None:
        while run.next_line_audio_index < len(run.lines):
            idx = run.next_line_audio_index
            state = self._line_audio_state(run, idx)
            if not state["sealed"] or state["pending"] > 0:
                break
            if not state["emitted"]:
                status, event = build_line_audio_event(idx, state)
                if "generation" in state:
                    event["_generation"] = state["generation"]
                if not await self._put_with_cancel(
                    run.event_queue,
                    event,
                    run.cancel_event,
                    run.shutdown_event,
                ):
                    return
                state["emitted"] = True
                state["status"] = status
            run.next_line_audio_index += 1

    async def _publish_line(self, run: _StreamRun, line: dict[str, Any]) -> bool:
        if "act" in line:
            line["act"] = sanitize_act(
                line["act"],
                self.acting_menu,
                line_index=line.get("index", 0),
                character=self.character_name,
                current_pose=run.current_pose,
            )
            if "pose" in line["act"]:
                run.current_pose = line["act"]["pose"]
            scene = line["act"].get("scene")
            if isinstance(scene, str) and scene:
                if scene == run.current_scene:
                    line["act"].pop("scene", None)
                else:
                    run.current_scene = scene
        run.lines.append(line)
        event: dict[str, Any] = {
            "event": "line",
            "data": line,
            "_generation": run.parser.reply_generation,
        }
        # A non-lines fallback line is presentation-only. History keeps lines_json NULL.
        # The stamp survives an unmatched </think> resetting the scanner before the pump runs.
        if run.parser.line_scanner.format == "lines":
            event["_history"] = True
        return await self._put_with_cancel(
            run.event_queue, event, run.cancel_event, run.shutdown_event,
        )

    async def _publish_fallback_line(
        self, run: _StreamRun, zh: str, ja: str, emotion: str | None,
    ) -> bool:
        """Publish one whole-reply line once its text is final, before TTS returns."""
        if run.lines or (not zh.strip() and not ja.strip()):
            return False
        line = make_line(0, zh, ja, emotion)
        # The voice reads the whole reply with its declared emotion or stage cue (（笑）, *叹气*);
        # a keyword in the Japanese alone (ありがとう) must not put a different face on the portrait.
        reply_emotion = run.parser.tts_emotion or emotion
        if reply_emotion:
            line["emotion"] = reply_emotion
        return await self._publish_line(run, line)

    async def _bind_fallback_chunks(self, run: _StreamRun) -> None:
        """Attach every whole-reply TTS chunk to presentation line 0."""
        async with run.line_audio_lock:
            state = self._line_audio_state(run, 0)
            state["generation"] = run.parser.reply_generation
            for idx in range(run.chunk_counter):
                if run.chunk_results[idx].get("generation", 0) < run.obsolete_before:
                    continue
                if run.chunk_line_map.get(idx) is not None:
                    continue
                run.chunk_line_map[idx] = 0
                if run.chunk_results[idx]["settled"]:
                    self._attach_chunk_result(run, idx, 0)
                else:
                    state["pending"] += 1

    async def _adopt_reply_generation(self, run: _StreamRun, *, has_reply: bool = False) -> None:
        """Drop draft state from before an unmatched close tag once a real reply follows it."""
        generation = run.parser.reply_generation
        if generation == run.line_generation:
            return
        if not has_reply and not run.parser.line_scanner.lines:
            return
        # The worker may be inside _emit_line_audio_locked; resetting its cursor without
        # the lock would let it step past the new line 0.
        async with run.line_audio_lock:
            run.obsolete_before = generation
            for index in list(run.chunk_line_map):
                run.chunk_line_map[index] = None
            run.audio_chunks.clear()
            run.lines.clear()
            run.announced_lines.clear()
            run.line_audio_states.clear()
            run.next_line_audio_index = 0
            run.current_pose = run.initial_pose
            run.current_scene = None
            run.line_generation = generation
            run.lead_voice_queued = False
            run.tts_pipe.reset_lead_line()

    @staticmethod
    def _plan_line_tts_jobs(
        run: _StreamRun,
        raw_ja: str,
    ) -> tuple[list[tuple[str, bool, str | None]], bool]:
        """Plans TTS jobs for one structured line: splits only the first voiced line when long.

        Returns ``(jobs, is_lead_line)`` where each job is ``(clause_text, has_normalized, normalized_text)``.
        Precomputed ``normalized_text`` avoids redundant ``normalize_japanese_for_tts`` calls in the worker.
        """
        if run.lead_voice_queued:
            return [(raw_ja, False, None)], False
        if not raw_ja or not raw_ja.strip():
            return [(raw_ja, True, None)], False

        candidate_clauses = split_lead_voice_clauses(raw_ja)
        if len(candidate_clauses) == 2:
            norm_head = run.tts_pipe.normalize_vocal_sentence(candidate_clauses[0])
            norm_tail = run.tts_pipe.normalize_vocal_sentence(candidate_clauses[1])
            if norm_head is not None and norm_tail is not None:
                run.lead_voice_queued = True
                return [
                    (candidate_clauses[0], True, norm_head),
                    (candidate_clauses[1], True, norm_tail),
                ], True
            if norm_head is not None or norm_tail is not None:
                # One half stripped down to non-vocal content (e.g. long stage cue); keep whole line single-chunk.
                run.lead_voice_queued = True
                return [(raw_ja, False, None)], True
            whole_norm = run.tts_pipe.normalize_vocal_sentence(raw_ja)
            if whole_norm is not None:
                run.lead_voice_queued = True
                return [(raw_ja, True, whole_norm)], True
            return [(raw_ja, True, None)], False

        cleaned = run.tts_pipe.normalize_vocal_sentence(raw_ja)
        if cleaned is not None:
            run.lead_voice_queued = True
            return [(raw_ja, True, cleaned)], True
        return [(raw_ja, True, None)], False

    async def _queue_lines(self, run: _StreamRun) -> None:
        """Publish completed lines before queueing synthesis jobs (splitting long lead lines into 2 clauses)."""
        await self._adopt_reply_generation(run)
        for line in run.parser.normalized_lines(start_index=len(run.lines)):
            index = line["index"]
            generation = run.parser.reply_generation
            planned_jobs, is_lead_line = self._plan_line_tts_jobs(run, line["ja"])
            state = self._line_audio_state(run, index)
            # Reserve before publishing: the worker may finish a previous line
            # while the producer is waiting for event-queue space.
            state["generation"] = generation
            state["pending"] = len(planned_jobs)
            state["sealed"] = True
            for _ in planned_jobs:
                c_idx = run.chunk_counter
                run.chunk_counter += 1
                run.chunk_line_map[c_idx] = index
                run.chunk_results[c_idx] = {
                    "settled": False, "chunk": None, "error": None,
                    "generation": generation,
                }
            await self._publish_line(run, line)
            run.profiler.record_first_sentence()
            line_text_lang = "zh" if is_chinese_voice_text(line["ja"]) else None
            enqueued_at = time.perf_counter()
            for clause_text, has_normalized, normalized_text in planned_jobs:
                item: dict[str, Any] = {
                    "line": index,
                    "ja": clause_text,
                    "emotion": line["emotion"],
                    "generation": generation,
                    "enqueued_at": enqueued_at,
                    "is_lead_line": is_lead_line,
                }
                if has_normalized:
                    item["normalized_text"] = normalized_text
                if line_text_lang:
                    # The model wrote Chinese into ja; read it as Chinese, as plain replies are.
                    item["text_lang"] = line_text_lang
                if not await self._put_with_cancel(
                    run.tts_queue, item, run.cancel_event, run.shutdown_event,
                ):
                    return

    async def _queue_sentences(
        self,
        run: _StreamRun,
        chunks: list[str],
        *,
        raw_chinese: str | None = None,
    ) -> None:
        """Queue fallback sentence chunks for TTS when no structured lines are scanned."""
        for chunk in chunks:
            if not chunk:
                continue
            if run.fallback_speaker_checked_gen != run.parser.reply_generation:
                run.fallback_speaker_checked_gen = run.parser.reply_generation
                zh_ref = raw_chinese if raw_chinese is not None else run.parser.chinese_extracted
                _, chunk = strip_speaker_label(zh_ref, chunk, self.character_name)
                if not chunk:
                    continue
            run.profiler.record_first_sentence()
            c_idx = run.chunk_counter
            run.chunk_counter += 1
            run.chunk_line_map[c_idx] = None
            run.chunk_results[c_idx] = {
                "settled": False, "chunk": None, "error": None,
                "generation": run.parser.reply_generation,
            }
            if not await self._put_with_cancel(
                run.tts_queue,
                (chunk, run.parser.reply_generation, run.parser.voice_text_lang(chunk), time.perf_counter()),
                run.cancel_event,
                run.shutdown_event,
            ):
                return

    def _note_reply_progress(self, run: _StreamRun, stage: str) -> None:
        """Queues one generic in-progress frame, at most once per few seconds."""
        now = time.monotonic()
        if now - run.last_progress_at < REPLY_PROGRESS_MIN_INTERVAL_SECONDS:
            return
        try:
            run.event_queue.put_nowait({"event": "progress", "data": {"stage": stage}})
        except asyncio.QueueFull:
            return
        run.last_progress_at = now

    async def _note_voice_tail(self, run: _StreamRun) -> None:
        """Tells the client once that the text is final and only voice is left.

        The client may then let the player write the next message while the
        last lines are still synthesizing. Unlike the thinking frames this one
        is not throttled: it is sent at most once per reply.
        """
        if run.cancel_event and run.cancel_event.is_set():
            return
        async with run.line_audio_lock:
            waiting = any(
                not result["settled"] and result.get("generation", 0) >= run.obsolete_before
                for result in run.chunk_results.values()
            )
        if not waiting:
            return
        await self._put_with_cancel(
            run.event_queue,
            {"event": "progress", "data": {"stage": "voice"}},
            run.cancel_event,
            run.shutdown_event,
        )

    async def _llm_producer(self, run: _StreamRun) -> None:
        """Producer task streaming LLM tokens, extracting sentences, and feeding TTS and event queues."""
        cancel_event = run.cancel_event
        llm_pipe = run.llm_pipe
        text_pipe = run.text_pipe
        profiler = run.profiler
        event_queue = run.event_queue
        tts_queue = run.tts_queue
        t_start = run.t_start
        hook_token = bind_stream_progress_hook(lambda stage: self._note_reply_progress(run, stage))
        try:
            async for token in llm_pipe.stream_tokens():
                if cancel_event and cancel_event.is_set():
                    break
                delta_ch, completed_sentences, current_emo = text_pipe.feed_token(token)
                if run.parser.is_thinking:
                    self._note_reply_progress(run, "thinking")
                if delta_ch:
                    await self._adopt_reply_generation(run, has_reply=True)
                    profiler.record_llm_first_token()
                    if run.ttft_ms == 0.0:
                        run.ttft_ms = (time.perf_counter() - t_start) * 1000.0
                    ok = await self._put_with_cancel(event_queue, {
                        "event": "text",
                        "data": {
                            "delta_chinese": delta_ch,
                            "emotion": current_emo,
                        },
                        "_generation": run.parser.reply_generation,
                    }, cancel_event, run.shutdown_event)
                    if not ok:
                        break
                if run.parser.line_scanner.format == "lines":
                    await self._queue_lines(run)
                elif completed_sentences:
                    await self._adopt_reply_generation(run, has_reply=True)
                    await self._queue_sentences(run, completed_sentences)

            full_ch, full_ja, rem_ch, rem_sentences, final_emo = text_pipe.finalize()
            if (full_ch or "").strip() or (full_ja or "").strip():
                await self._adopt_reply_generation(run, has_reply=True)
            elif run.parser.reply_generation != run.line_generation and run.lines:
                # The close tag cleared the parser, and nothing after it became a new reply.
                # The lines already shown and queued for voice are the reply.
                full_ch = "".join(line.get("zh") or "" for line in run.lines)
                full_ja = "".join(line.get("ja") or "" for line in run.lines)
                rem_ch = ""
                rem_sentences = []
                if not run.parser.emotion_extracted:
                    for line in run.lines:
                        if line.get("emotion"):
                            run.parser.emotion_extracted = line["emotion"]
                            break
                final_emo = run.parser.emotion_extracted or final_emo
            raw_fallback_ch: str | None = None
            if run.parser.line_scanner.format != "lines" and not run.lines:
                raw_fallback_ch = full_ch
                full_ch, full_ja = strip_speaker_label(full_ch, full_ja, self.character_name)
                if rem_ch == raw_fallback_ch:
                    rem_ch = full_ch
            run.final_result["chinese"] = full_ch
            run.final_result["japanese"] = full_ja
            if rem_ch and not (cancel_event and cancel_event.is_set()):
                profiler.record_llm_first_token()
                if run.ttft_ms == 0.0:
                    run.ttft_ms = (time.perf_counter() - t_start) * 1000.0
                await self._put_with_cancel(event_queue, {
                    "event": "text",
                    "data": {
                        "delta_chinese": rem_ch,
                        "emotion": final_emo,
                    },
                    "_generation": run.parser.reply_generation,
                }, cancel_event, run.shutdown_event)
            if not (cancel_event and cancel_event.is_set()):
                if run.parser.line_scanner.format == "lines":
                    await self._queue_lines(run)
                else:
                    published = await self._publish_fallback_line(run, full_ch, full_ja, final_emo)
                    await self._queue_sentences(run, rem_sentences, raw_chinese=raw_fallback_ch)
                    if published and not (cancel_event and cancel_event.is_set()):
                        await self._bind_fallback_chunks(run)
                        async with run.line_audio_lock:
                            self._line_audio_state(run, 0)["sealed"] = True
                        await self._try_emit_line_audio(run)
                run.reply_complete = True
                await self._note_voice_tail(run)
        except Exception as exc:
            if getattr(exc, "is_truncation", False):
                run.truncation_error = exc
            logger.error("LLM Producer error: %s", exc)
            rem_ch, rem_emo = "", None
            if "chinese" not in run.final_result:
                try:
                    p_ch, p_ja, rem_ch, _, rem_emo = text_pipe.finalize()
                    if run.parser.line_scanner.format != "lines" and not run.lines:
                        raw_p_ch = p_ch
                        p_ch, p_ja = strip_speaker_label(p_ch, p_ja, self.character_name)
                        if rem_ch == raw_p_ch:
                            rem_ch = p_ch
                    if p_ch:
                        run.final_result["chinese"] = p_ch
                    if p_ja and not run.final_result.get("japanese"):
                        run.final_result["japanese"] = p_ja
                except Exception as finalize_err:
                    logger.debug("Non-critical: error finalizing text_pipe on LLM error: %s", finalize_err)
            if rem_ch.strip() and not (cancel_event and cancel_event.is_set()):
                # A prose reply is held back while streaming. Early exit or teardown keeps
                # the finalized text, and the page stops reading at the error, so it needs
                # the text before the error.
                await self._adopt_reply_generation(run, has_reply=True)
                await self._put_with_cancel(event_queue, {
                    "event": "text",
                    "data": {"delta_chinese": rem_ch, "emotion": rem_emo},
                    "_generation": run.parser.reply_generation,
                }, cancel_event, run.shutdown_event)
            # Provider and connection failures reach the user as a Chinese next step
            # (missing key, private endpoint, quota...) instead of the raw upstream text.
            payload = chat_error_payload(
                exc,
                provider_id=self.actual_provider_id,
                api_key_configured=getattr(
                    self.adapter, "api_key_configured", bool(str(getattr(self.adapter, "api_key", "") or "").strip())
                ),
            )
            if run.truncation_error is not None and run.lines:
                # The lines on the stage are complete and kept. Let their voice finish first.
                run.held_error = {"event": "error", "data": payload}
            else:
                await self._put_with_cancel(
                    event_queue, {"event": "error", "data": payload}, cancel_event, run.shutdown_event,
                )
        finally:
            reset_stream_progress_hook(hook_token)
            await self._put_with_cancel(tts_queue, None, cancel_event, run.shutdown_event)
            await self._put_with_cancel(event_queue, _SENTINEL, cancel_event, run.shutdown_event)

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
        final_result = getattr(run, "final_result", None) or {}
        parser = getattr(run, "parser", None)
        partial_ch = str(final_result.get("chinese") or getattr(parser, "chinese_extracted", "") or "")
        partial_ja = str(final_result.get("japanese") or getattr(parser, "japanese_extracted", "") or "")
        if (
            not (partial_ch or "").strip()
            and not (partial_ja or "").strip()
            and getattr(parser, "reply_generation", 0) != getattr(run, "line_generation", 0)
        ):
            kept = getattr(run, "announced_lines", None) or getattr(run, "lines", None) or ()
            if kept:
                partial_ch = "".join(line.get("zh") or "" for line in kept)
                partial_ja = "".join(line.get("ja") or "" for line in kept)
        elif (
            (partial_ch or partial_ja)
            and getattr(getattr(parser, "line_scanner", None), "format", None) != "lines"
            and not getattr(run, "lines", None)
            and not final_result.get("chinese")
            and not final_result.get("japanese")
        ):
            partial_ch, partial_ja = strip_speaker_label(
                partial_ch, partial_ja, getattr(self, "character_name", None),
            )
        return partial_ch, partial_ja

    @staticmethod
    def _stopped_reply_complete(run: _StreamRun) -> bool:
        """True when a stop came while only the voice was pending, not mid-text or after an error."""
        return bool(
            getattr(run, "reply_complete", False)
            and not getattr(run, "error_seen", False)
            and getattr(run, "truncation_error", None) is None
        )

    def _hold_kept_reply_affection(self, policy: Mapping[str, Any]) -> None:
        """Leaves a just-kept finished reply's affection for the shielded teardown to settle once."""
        if policy.get("settle_affection") and self.persisted_assistant:
            self.affection.hold_kept_reply(policy["content_chinese"], policy["content_japanese"])

    async def _finalize_early_exit(
        self,
        run: _StreamRun,
        error_seen: bool,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Handles early termination due to pipeline errors or client cancellation."""
        cancel_event = run.cancel_event
        is_cancelled = bool(cancel_event and cancel_event.is_set())
        logger.info(
            "Stream chat ended early (error=%s, cancelled=%s) for session %s",
            error_seen,
            is_cancelled,
            self.session_id,
        )
        # Request stop immediately; teardown reaps both tasks before persistence.
        request_pipeline_stop(run)

        partial_ch, partial_ja = self._effective_partial_text(run)
        reply_complete = self._stopped_reply_complete(run)
        policy = decide_early_exit_policy(
            announced_lines=run.announced_lines,
            line_audio_states=run.line_audio_states,
            partial_chinese=partial_ch,
            partial_japanese=partial_ja,
            cancel_flagged=is_cancelled,
            is_truncation=getattr(run, "truncation_error", None) is not None,
            persisted_assistant=self.persisted_assistant,
            has_user_message=self.user_msg is not None,
            reply_complete=reply_complete,
        )
        run.persisted_lines = policy["persisted_lines"]

        if policy["emit_truncated_done"]:
            if policy["db_action"] == "persist_partial":
                await self.turn_store.save_partial(
                    content_chinese=policy["content_chinese"],
                    content_japanese=policy["content_japanese"],
                    lines=policy["persisted_lines"],
                    latency_ms=int((time.perf_counter() - run.t_start) * 1000),
                    on_committed=lambda: self._hold_kept_reply_affection(policy),
                )
            reply_format = (
                "lines"
                if run.parser.line_scanner.format == "lines" or policy["persisted_lines"]
                else run.parser.line_scanner.format
            )
            yield build_early_done_event(
                partial_chinese=policy["content_chinese"],
                partial_japanese=policy["content_japanese"],
                snapshot_lines=policy["persisted_lines"],
                reply_format=reply_format,
                message_id=self.persisted_message_id,
                truncated=not (is_cancelled and reply_complete),
            )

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
        """Resolves optional player branch choices for a completed turn.

        Creator-authored story-event choices (>= 2 items) take precedence over optional
        LLM-emitted top-level ``choices`` extracted from the raw reply buffer.
        """
        if not has_meaningful_content or truncated:
            return []
        if isinstance(self.story_event, Mapping):
            story_choices = normalize_reply_choices(self.story_event.get("choices"))
            if len(story_choices) >= 2:
                return story_choices
        raw_buffer = getattr(parser, "buffer", "")
        if isinstance(raw_buffer, str) and raw_buffer:
            return extract_reply_choices(raw_buffer)
        return []

    async def _finalize_success(
        self,
        run: _StreamRun,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """Performs success-path finalization: WAV concat, metrics, DB persist, affection, and done event."""
        parser = run.parser
        audio_chunks = run.audio_chunks
        t_start = run.t_start
        cancel_event = run.cancel_event

        full_chinese = run.final_result.get("chinese") or parser.chinese_extracted
        full_japanese = run.final_result.get("japanese") or parser.japanese_extracted
        final_emotion = classify_emotion(full_chinese, full_japanese, parser.emotion_extracted)
        lines_truncated = bool(getattr(parser, "lines_truncated", False))

        policy = decide_completion_policy(
            announced_lines=run.announced_lines,
            line_audio_states=run.line_audio_states,
            final_chinese=full_chinese,
            final_japanese=full_japanese,
            lines_truncated=lines_truncated,
            cancel_flagged=bool(cancel_event and cancel_event.is_set()),
            last_finish_reason=getattr(self.adapter, "last_finish_reason", None),
        )
        run.persisted_lines = policy["persisted_lines"]

        if policy["abort_empty_reply"]:
            await self.turn_store.withdraw_user_message()
            run.error_seen = True
            err = EmptyReplyError(policy["empty_error_text"], stopped_on_length=policy["stopped_on_length"])
            yield {"event": "error", "data": chat_error_payload(err)}
            return

        # Concatenate chunks into a master WAV in a worker thread.
        total_audio_url = await self._concat_audio_chunks(audio_chunks) if policy["concat_audio"] else ""

        total_latency = int((time.perf_counter() - t_start) * 1000)
        ttft_ms = run.ttft_ms if run.ttft_ms != 0.0 else float(total_latency)
        # 0.0 means the turn produced no audio (same as the column default),
        # not that the first line arrived as late as the whole turn.
        tts_first_chunk_ms = run.tts_first_chunk_ms

        metric_record = await self.metrics_collector.record_chat_turn(
            session_id=self.session_id,
            channel="web",
            provider_id=self.actual_provider_id,
            model_name=self.model_name,
            messages=self.messages,
            chinese=full_chinese,
            japanese=full_japanese,
            ttft_ms=ttft_ms,
            tts_first_chunk_ms=tts_first_chunk_ms,
            total_latency_ms=float(total_latency),
            tts_cached_chunks=run.tts_cached_chunks,
            tts_generated_chunks=run.tts_generated_chunks,
            first_tts_queue_wait_ms=run.profiler.first_tts_queue_wait_ms,
            first_tts_synth_ms=run.profiler.first_tts_synth_ms,
            first_tts_cached=run.profiler.first_tts_cached,
        )

        db_action, has_meaningful_content = decide_turn_message_action(
            full_chinese=full_chinese, full_japanese=full_japanese,
        )
        if db_action == "persist_full":
            await self.turn_store.save_full(
                content_chinese=full_chinese,
                content_japanese=full_japanese,
                lines=policy["persisted_lines"],
                audio_url=total_audio_url,
                latency_ms=total_latency,
            )
        else:
            await self.turn_store.withdraw_user_message()

        reply_format = (
            "lines"
            if parser.line_scanner.format == "lines" or policy["persisted_lines"]
            else parser.line_scanner.format
        )
        clean_chunks = self._clean_audio_chunks(audio_chunks, include_line=reply_format == "lines")
        if has_meaningful_content:
            affection_res, final_emotion = await self.affection.settle(full_chinese, final_emotion)
        else:
            # The empty reply withdrew the user's message, so the turn earns nothing and
            # sending it again cannot count twice.
            affection_res = self.affection.fallback(final_emotion)
        final_tts_params = self._build_final_tts_params(parser, self.ai_adaptive_voice)

        cancel_flagged = bool(cancel_event and cancel_event.is_set())
        is_truncated = bool(cancel_flagged or not has_meaningful_content or lines_truncated)
        done_story_event = (
            {k: v for k, v in self.story_event.items() if k != "choices"}
            if has_meaningful_content and isinstance(self.story_event, Mapping)
            else None
        )
        resolved_choices = self._resolve_turn_choices(
            parser,
            has_meaningful_content=has_meaningful_content,
            truncated=is_truncated,
        )

        # Emit final done event
        yield build_completion_done_event(
            full_chinese=full_chinese,
            full_japanese=full_japanese,
            final_lines=policy["persisted_lines"],
            reply_format=reply_format,
            final_emotion=final_emotion,
            affection=affection_res,
            metrics=metric_record,
            total_audio_url=total_audio_url,
            chunks=clean_chunks,
            latency_ms=total_latency,
            tts_params=final_tts_params,
            persisted_message_id=self.persisted_message_id,
            telemetry=run.profiler.to_dict(),
            cancel_flagged=cancel_flagged,
            has_meaningful_content=has_meaningful_content,
            lines_truncated=lines_truncated,
            # A withdrawn (empty) reply did not play the story beat.
            story_event=done_story_event,
            choices=resolved_choices,
        )

    async def _teardown(self, run: _StreamRun) -> None:
        """Finally-block teardown: cancels scheduled generation, reaps background tasks, ensures DB persistence."""
        # A disconnected request's AnyIO scope cancels every unshielded cleanup
        # await, including history writes. This scope contains no yielded events.
        with CancelScope(shield=True):
            await self._finish_teardown(run)

    async def _finish_teardown(self, run: _StreamRun) -> None:
        """Release owned pipeline tasks and settle this turn's database state."""
        await reap_pipeline_tasks(run)
        await self._settle_unsaved_turn(run)
        run.profiler.print_waterfall()

    async def _settle_unsaved_turn(self, run: _StreamRun) -> None:
        """Keep or withdraw a turn the stream left unsaved, then settle a kept stopped reply's affection."""
        # If the stream exited abruptly (e.g. client disconnect / GeneratorExit)
        # without having persisted the assistant message:
        partial_ch, partial_ja = self._effective_partial_text(run)
        teardown_policy = decide_teardown_policy(
            announced_lines=getattr(run, "announced_lines", ()),
            line_audio_states=getattr(run, "line_audio_states", {}),
            partial_chinese=partial_ch,
            partial_japanese=partial_ja,
            persisted_assistant=self.persisted_assistant,
            has_user_message=self.user_msg is not None,
            persisted_lines=getattr(run, "persisted_lines", None),
            reply_complete=self._stopped_reply_complete(run),
        )
        if teardown_policy["db_action"] == "persist_partial":
            await self.turn_store.save_partial(
                content_chinese=teardown_policy["content_chinese"],
                content_japanese=teardown_policy["content_japanese"],
                lines=teardown_policy["lines"],
                latency_ms=int((time.perf_counter() - run.t_start) * 1000),
                on_committed=lambda: self._hold_kept_reply_affection(teardown_policy),
            )
        elif teardown_policy["db_action"] == "prune_user":
            await self.turn_store.withdraw_user_message()
        # A stopped reply the model had finished counts like a completed turn.
        if self.affection.held_reply is not None:
            await self.affection.settle_held_reply(run.parser.emotion_extracted)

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

        run = self._init_stream_run()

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


__all__ = [
    "StreamCoordinator",
    "SseKeepAlive",
    "_SENTINEL",
    "_CANCEL_SENTINEL",
]
