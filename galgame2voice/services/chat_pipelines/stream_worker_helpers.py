"""
Line/chunk state and TTS planning helpers extracted from ``stream_workers.py``.
"""

from __future__ import annotations

from typing import Any, Callable

from galgame2voice.utils.text_splitter import split_lead_voice_clauses

from .acting_menu import sanitize_act
from .line_builder import make_line
from .stream_finalizer import _StreamRun
from .stream_snapshot import build_line_audio_event, new_line_audio_state

__all__ = [
    "adopt_reply_generation",
    "attach_chunk_result",
    "bind_fallback_chunks",
    "emit_line_audio_locked",
    "line_audio_state",
    "plan_line_tts_jobs",
    "publish_fallback_line",
    "publish_line",
    "settle_chunk",
    "try_emit_line_audio",
]


def line_audio_state(run: _StreamRun, index: int) -> dict[str, Any]:
    return run.line_audio_states.setdefault(index, new_line_audio_state(index))


def attach_chunk_result(run: _StreamRun, chunk_index: int, line: int) -> None:
    result = run.chunk_results[chunk_index]
    state = line_audio_state(run, line)
    if result["error"]:
        state["errors"].append(result["error"])
    elif result["chunk"]:
        chunk = result["chunk"]
        state["chunks"].append({
            "index": chunk_index,
            "line": line,
            "audio_url": chunk["audio_url"],
            "sentence": chunk["sentence"],
        })


def settle_chunk(
    run: _StreamRun,
    chunk_index: int,
    *,
    chunk: dict[str, Any] | None = None,
    error: str | None = None,
) -> int | None:
    result = run.chunk_results[chunk_index]
    result.update(settled=True, chunk=chunk, error=error)
    line = run.chunk_line_map.get(chunk_index)
    if line is None:
        return None
    line_audio_state(run, line)["pending"] -= 1
    attach_chunk_result(run, chunk_index, line)
    return line


async def try_emit_line_audio(coordinator: Any, run: _StreamRun) -> None:
    # Both producer and worker can settle a line. Hold the lock across the
    # queue await so neither task can advance the other's shared cursor.
    async with run.line_audio_lock:
        await coordinator._emit_line_audio_locked(run)


async def emit_line_audio_locked(coordinator: Any, run: _StreamRun) -> None:
    while run.next_line_audio_index < len(run.lines):
        idx = run.next_line_audio_index
        state = coordinator._line_audio_state(run, idx)
        if not state["sealed"] or state["pending"] > 0:
            break
        if not state["emitted"]:
            status, event = build_line_audio_event(idx, state)
            if "generation" in state:
                event["_generation"] = state["generation"]
            if not await coordinator._put_with_cancel(
                run.event_queue,
                event,
                run.cancel_event,
                run.shutdown_event,
            ):
                return
            state["emitted"] = True
            state["status"] = status
        run.next_line_audio_index += 1


async def publish_line(
    coordinator: Any,
    run: _StreamRun,
    line: dict[str, Any],
    *,
    sanitize_act_fn: Callable[..., Any] = sanitize_act,
) -> bool:
    if "act" in line:
        line["act"] = sanitize_act_fn(
            line["act"],
            coordinator.acting_menu,
            line_index=line.get("index", 0),
            character=coordinator.character_name,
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
    return await coordinator._put_with_cancel(
        run.event_queue, event, run.cancel_event, run.shutdown_event,
    )


async def publish_fallback_line(
    coordinator: Any,
    run: _StreamRun,
    zh: str,
    ja: str,
    emotion: str | None,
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
    return await coordinator._publish_line(run, line)


async def bind_fallback_chunks(coordinator: Any, run: _StreamRun) -> None:
    """Attach every whole-reply TTS chunk to presentation line 0."""
    async with run.line_audio_lock:
        state = coordinator._line_audio_state(run, 0)
        state["generation"] = run.parser.reply_generation
        for idx in range(run.chunk_counter):
            if run.chunk_results[idx].get("generation", 0) < run.obsolete_before:
                continue
            if run.chunk_line_map.get(idx) is not None:
                continue
            run.chunk_line_map[idx] = 0
            if run.chunk_results[idx]["settled"]:
                coordinator._attach_chunk_result(run, idx, 0)
            else:
                state["pending"] += 1


async def adopt_reply_generation(run: _StreamRun, *, has_reply: bool = False) -> None:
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


def plan_line_tts_jobs(
    run: _StreamRun,
    raw_ja: str,
    *,
    enable_clause_split: bool | None = None,
) -> tuple[list[tuple[str, bool, str | None]], bool]:
    """Plans TTS jobs for one structured line: splits only the first voiced line when long.

    Returns ``(jobs, is_lead_line)`` where each job is ``(clause_text, has_normalized, normalized_text)``.
    Precomputed ``normalized_text`` avoids redundant ``normalize_japanese_for_tts`` calls in the worker.
    """
    if run.lead_voice_queued:
        return [(raw_ja, False, None)], False
    if not raw_ja or not raw_ja.strip():
        return [(raw_ja, True, None)], False

    if enable_clause_split is None:
        from . import stream_workers

        split_enabled = stream_workers.ENABLE_LEAD_CLAUSE_SPLIT
    else:
        split_enabled = enable_clause_split
    if not split_enabled:
        cleaned = run.tts_pipe.normalize_vocal_sentence(raw_ja)
        if cleaned is not None:
            run.lead_voice_queued = True
            return [(raw_ja, True, cleaned)], True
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
