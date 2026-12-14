"""
Stream run state, SSE keep-alive frame, and turn finalization/teardown helpers
extracted from ``stream_coordinator.py``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, AsyncGenerator, Mapping
from anyio import CancelScope

from galgame2voice.services.emotion_classifier import classify_emotion
from galgame2voice.utils.error_diagnostics import EmptyReplyError, chat_error_payload
from galgame2voice.utils.profiler import ChatTurnProfiler

from .audio_concat import concat_audio_chunks
from .line_scanner import strip_speaker_label
from .llm_pipeline import LlmStreamPipeline
from .reply_contract import extract_reply_choices, normalize_reply_choices
from .stream_lifecycle import reap_pipeline_tasks, request_pipeline_stop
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
    clean_audio_chunks,
)
from .text_pipeline import TextSegmentationPipeline
from .tts_pipeline import TtsStreamPipeline

logger = logging.getLogger("galgame2voice.services.chat_pipelines.stream_finalizer")

__all__ = [
    "SseKeepAlive",
    "_StreamRun",
    "build_final_tts_params",
    "clean_audio_chunks",
    "concat_audio_chunks",
    "effective_partial_text",
    "finalize_early_exit",
    "finalize_success",
    "finish_teardown",
    "hold_kept_reply_affection",
    "resolve_turn_choices",
    "settle_unsaved_turn",
    "stopped_reply_complete",
    "teardown_stream",
]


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


def effective_partial_text(
    run: _StreamRun,
    *,
    character_name: str | None = None,
) -> tuple[str, str]:
    """Resolves the best available partial (chinese, japanese) reply text for early exit or teardown."""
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
            partial_ch, partial_ja, character_name,
        )
    return partial_ch, partial_ja


def stopped_reply_complete(run: _StreamRun) -> bool:
    """True when a stop came while only the voice was pending, not mid-text or after an error."""
    return bool(
        getattr(run, "reply_complete", False)
        and not getattr(run, "error_seen", False)
        and getattr(run, "truncation_error", None) is None
    )


def resolve_turn_choices(
    parser: Any,
    *,
    story_event: Mapping[str, Any] | None,
    has_meaningful_content: bool,
    truncated: bool,
) -> list[str]:
    """Resolves optional player branch choices for a completed turn.

    Creator-authored story-event choices (>= 2 items) take precedence over optional
    LLM-emitted top-level ``choices`` extracted from the raw reply buffer.
    """
    if not has_meaningful_content or truncated:
        return []
    if isinstance(story_event, Mapping):
        story_choices = normalize_reply_choices(story_event.get("choices"))
        if len(story_choices) >= 2:
            return story_choices
    raw_buffer = getattr(parser, "buffer", "")
    if isinstance(raw_buffer, str) and raw_buffer:
        return extract_reply_choices(raw_buffer)
    return []


def hold_kept_reply_affection(coordinator: Any, policy: Mapping[str, Any]) -> None:
    """Leaves a just-kept finished reply's affection for the shielded teardown to settle once."""
    if policy.get("settle_affection") and coordinator.persisted_assistant:
        coordinator.affection.hold_kept_reply(policy["content_chinese"], policy["content_japanese"])


async def finalize_early_exit(
    coordinator: Any,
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
        coordinator.session_id,
    )
    # Request stop immediately; teardown reaps both tasks before persistence.
    request_pipeline_stop(run)

    partial_ch, partial_ja = coordinator._effective_partial_text(run)
    reply_complete = coordinator._stopped_reply_complete(run)
    policy = decide_early_exit_policy(
        announced_lines=run.announced_lines,
        line_audio_states=run.line_audio_states,
        partial_chinese=partial_ch,
        partial_japanese=partial_ja,
        cancel_flagged=is_cancelled,
        is_truncation=getattr(run, "truncation_error", None) is not None,
        persisted_assistant=coordinator.persisted_assistant,
        has_user_message=coordinator.user_msg is not None,
        reply_complete=reply_complete,
    )
    run.persisted_lines = policy["persisted_lines"]

    if policy["emit_truncated_done"]:
        if policy["db_action"] == "persist_partial":
            await coordinator.turn_store.save_partial(
                content_chinese=policy["content_chinese"],
                content_japanese=policy["content_japanese"],
                lines=policy["persisted_lines"],
                latency_ms=int((time.perf_counter() - run.t_start) * 1000),
                on_committed=lambda: coordinator._hold_kept_reply_affection(policy),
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
            message_id=coordinator.persisted_message_id,
            truncated=not (is_cancelled and reply_complete),
        )


async def finalize_success(
    coordinator: Any,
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
        last_finish_reason=getattr(coordinator.adapter, "last_finish_reason", None),
    )
    run.persisted_lines = policy["persisted_lines"]

    if policy["abort_empty_reply"]:
        await coordinator.turn_store.withdraw_user_message()
        run.error_seen = True
        err = EmptyReplyError(policy["empty_error_text"], stopped_on_length=policy["stopped_on_length"])
        yield {"event": "error", "data": chat_error_payload(err)}
        return

    # Concatenate chunks into a master WAV in a worker thread.
    total_audio_url = await coordinator._concat_audio_chunks(audio_chunks) if policy["concat_audio"] else ""

    total_latency = int((time.perf_counter() - t_start) * 1000)
    ttft_ms = run.ttft_ms if run.ttft_ms != 0.0 else float(total_latency)
    # 0.0 means the turn produced no audio (same as the column default),
    # not that the first line arrived as late as the whole turn.
    tts_first_chunk_ms = run.tts_first_chunk_ms

    metric_record = await coordinator.metrics_collector.record_chat_turn(
        session_id=coordinator.session_id,
        channel="web",
        provider_id=coordinator.actual_provider_id,
        model_name=coordinator.model_name,
        messages=coordinator.messages,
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
        await coordinator.turn_store.save_full(
            content_chinese=full_chinese,
            content_japanese=full_japanese,
            lines=policy["persisted_lines"],
            audio_url=total_audio_url,
            latency_ms=total_latency,
        )
    else:
        await coordinator.turn_store.withdraw_user_message()

    reply_format = (
        "lines"
        if parser.line_scanner.format == "lines" or policy["persisted_lines"]
        else parser.line_scanner.format
    )
    clean_chunks = coordinator._clean_audio_chunks(audio_chunks, include_line=reply_format == "lines")
    if has_meaningful_content:
        affection_res, final_emotion = await coordinator.affection.settle(full_chinese, final_emotion)
    else:
        # The empty reply withdrew the user's message, so the turn earns nothing and
        # sending it again cannot count twice.
        affection_res = coordinator.affection.fallback(final_emotion)
    final_tts_params = coordinator._build_final_tts_params(parser, coordinator.ai_adaptive_voice)

    cancel_flagged = bool(cancel_event and cancel_event.is_set())
    is_truncated = bool(cancel_flagged or not has_meaningful_content or lines_truncated)
    done_story_event = (
        {k: v for k, v in coordinator.story_event.items() if k != "choices"}
        if has_meaningful_content and isinstance(coordinator.story_event, Mapping)
        else None
    )
    resolved_choices = coordinator._resolve_turn_choices(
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
        persisted_message_id=coordinator.persisted_message_id,
        telemetry=run.profiler.to_dict(),
        cancel_flagged=cancel_flagged,
        has_meaningful_content=has_meaningful_content,
        lines_truncated=lines_truncated,
        # A withdrawn (empty) reply did not play the story beat.
        story_event=done_story_event,
        choices=resolved_choices,
    )


async def teardown_stream(coordinator: Any, run: _StreamRun) -> None:
    """Finally-block teardown: cancels scheduled generation, reaps background tasks, ensures DB persistence."""
    # A disconnected request's AnyIO scope cancels every unshielded cleanup
    # await, including history writes. This scope contains no yielded events.
    with CancelScope(shield=True):
        await coordinator._finish_teardown(run)


async def finish_teardown(coordinator: Any, run: _StreamRun) -> None:
    """Release owned pipeline tasks and settle this turn's database state."""
    await reap_pipeline_tasks(run)
    await coordinator._settle_unsaved_turn(run)
    run.profiler.print_waterfall()


async def settle_unsaved_turn(coordinator: Any, run: _StreamRun) -> None:
    """Keep or withdraw a turn the stream left unsaved, then settle a kept stopped reply's affection."""
    # If the stream exited abruptly (e.g. client disconnect / GeneratorExit)
    # without having persisted the assistant message:
    partial_ch, partial_ja = coordinator._effective_partial_text(run)
    teardown_policy = decide_teardown_policy(
        announced_lines=getattr(run, "announced_lines", ()),
        line_audio_states=getattr(run, "line_audio_states", {}),
        partial_chinese=partial_ch,
        partial_japanese=partial_ja,
        persisted_assistant=coordinator.persisted_assistant,
        has_user_message=coordinator.user_msg is not None,
        persisted_lines=getattr(run, "persisted_lines", None),
        reply_complete=coordinator._stopped_reply_complete(run),
    )
    if teardown_policy["db_action"] == "persist_partial":
        await coordinator.turn_store.save_partial(
            content_chinese=teardown_policy["content_chinese"],
            content_japanese=teardown_policy["content_japanese"],
            lines=teardown_policy["lines"],
            latency_ms=int((time.perf_counter() - run.t_start) * 1000),
            on_committed=lambda: coordinator._hold_kept_reply_affection(teardown_policy),
        )
    elif teardown_policy["db_action"] == "prune_user":
        await coordinator.turn_store.withdraw_user_message()
    # A stopped reply the model had finished counts like a completed turn.
    if coordinator.affection.held_reply is not None:
        await coordinator.affection.settle_held_reply(run.parser.emotion_extracted)
