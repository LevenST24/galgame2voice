"""
Stream run state, SSE keep-alive frame, and turn finalization/teardown helpers
extracted from ``stream_coordinator.py``.
"""

from __future__ import annotations

import logging
import time
from typing import Any, AsyncGenerator, Mapping
from anyio import CancelScope

from galgame2voice.services.emotion_classifier import classify_emotion
from galgame2voice.utils.error_diagnostics import EmptyReplyError, chat_error_payload

from .audio_concat import concat_audio_chunks
from .stream_lifecycle import reap_pipeline_tasks, request_pipeline_stop
from .stream_persist_policy import (
    build_completion_done_event,
    decide_completion_policy,
    decide_early_exit_policy,
    decide_teardown_policy,
    decide_turn_message_action,
)
from .stream_run_state import (
    SseKeepAlive,
    _StreamRun,
    effective_partial_text,
    hold_kept_reply_affection,
    resolve_turn_choices,
    stopped_reply_complete,
)
from .stream_snapshot import (
    build_early_done_event,
    build_final_tts_params,
    clean_audio_chunks,
)
from .stream_workers import line_speaker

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
        usage=run.usage,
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
    _load_own_voice_again(coordinator, run)
    run.profiler.print_waterfall()


def _load_own_voice_again(coordinator: Any, run: _StreamRun) -> None:
    """「请人来」: a reply that ended with the guest leaves their voice in the engine.

    The next reply mostly opens with the chat's own character, so theirs is loaded while the player reads.
    """
    spoken = [line["act"] for line in run.lines if not line["act"].get("aside")]
    if coordinator.active_prof is None or not spoken or line_speaker(coordinator, spoken[-1]) is coordinator.active_prof:
        return
    try:
        from galgame2voice.services.voice_manager import get_initialized_voice_manager

        manager = get_initialized_voice_manager()
        if manager is not None:
            manager.schedule_profile_warmup(coordinator.active_prof)
    except Exception as exc:
        logger.debug("Skipped loading the character's voice again: %s", exc)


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
