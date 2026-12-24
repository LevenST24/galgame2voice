"""
Background LLM producer, TTS worker, and line/audio dispatch helpers
extracted from ``stream_coordinator.py``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable

from galgame2voice.adapters.base import (
    bind_stream_progress_hook,
    bind_stream_usage,
    reset_stream_progress_hook,
    reset_stream_usage,
)
from galgame2voice.services.builtin_characters import is_text_only_profile
from galgame2voice.services.emotion_classifier import detect_emotion_cue
from galgame2voice.utils.error_diagnostics import chat_error_payload
from galgame2voice.utils.logger import sanitize_error_detail
from galgame2voice.utils.text_splitter import split_lead_voice_clauses

from .acting_menu import sanitize_act
from .pose_changes import cue_motion, due_pose
from .scene_moves import reads_as
from .line_builder import make_line
from .line_scanner import strip_speaker_label
from .stream_run_state import _StreamRun
from .stream_lifecycle import _SENTINEL
from .stream_snapshot import build_line_audio_event, new_line_audio_state
from .voice_language import is_line_in_chinese, speaks_chinese

logger = logging.getLogger("galgame2voice.services.chat_pipelines.stream_workers")

# Reasoning deltas can arrive many times a second. One frame per few seconds
# renews the client's 120s idle budget. The thinking text is not included.
REPLY_PROGRESS_MIN_INTERVAL_SECONDS = 5.0

__all__ = [
    "REPLY_PROGRESS_MIN_INTERVAL_SECONDS",
    "adopt_reply_generation",
    "attach_chunk_result",
    "bind_fallback_chunks",
    "emit_line_audio_locked",
    "line_audio_state",
    "line_chunk_options",
    "note_reply_progress",
    "note_voice_tail",
    "plan_line_tts_jobs",
    "publish_fallback_line",
    "publish_line",
    "queue_lines",
    "queue_sentences",
    "run_llm_producer",
    "run_tts_worker",
    "settle_chunk",
    "start_lead_voice_early",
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


def _settle_pose(coordinator: Any, run: _StreamRun, line: dict[str, Any]) -> None:
    """Changes a pose the model has kept for too long, and calms one it changes too often in a reply."""
    menu, act = coordinator.acting_menu, line["act"]
    if not isinstance(menu, dict):
        return
    current = run.current_pose or menu.get("default_pose")
    wanted, face = act.get("pose", current), act.get("face")
    if wanted != current:
        # Going straight back to the pose that was just left looks like a twitch.
        restless = run.pose_changes >= MAX_POSE_CHANGES or wanted == run.pose_left
        if restless and (not face or face in (menu.get("look_faces") or {}).get(current, ())):
            del act["pose"]
            return
    elif not run.pose_changes:
        wanted = due_pose(menu, current, emotion=line.get("emotion"), face=face) or current
        if wanted != current:
            act["pose"] = wanted
    if wanted != current:
        run.pose_changes += 1
        run.pose_left = current


def _add_motion(run: _StreamRun, line: dict[str, Any]) -> None:
    """One small motion per reply that the words themselves ask for, if the model wrote none."""
    if not run.motion_used and not line["act"].get("motion"):
        motion = cue_motion(line.get("zh") or "", line.get("emotion"))
        if motion:
            line["act"]["motion"] = motion
    run.motion_used = run.motion_used or bool(line["act"].get("motion"))


def _follow_player_move(coordinator: Any, run: _StreamRun, line: dict[str, Any]) -> None:
    """Moves the background on the line that agrees to the player's proposal, if the model wrote no scene."""
    menu = coordinator.acting_menu
    proposal = menu.get("move_proposal") if isinstance(menu, dict) else None
    if not proposal or (run.current_scene is not None and not run.move_added):
        return
    act, before = line["act"], menu["current_scene"]
    if (act.get("scene") or act.get("place") or before) != before:
        return  # The model is already going somewhere.
    reading = reads_as(proposal, line.get("zh") or "")
    if run.move_added:
        # 「好啊。」 moved the stage, but 「不过今天不行」 follows: go back.
        if reading == "stay" and before:
            act["scene" if before in (*menu["scenes"], *(menu.get("other_scenes") or ())) else "place"] = before
            run.move_added = False
    elif reading == "go":
        act.pop("scene", None)
        act.pop("place", None)
        act.update({key: proposal[key] for key in ("scene", "place") if key in proposal})
        run.move_added = True


async def publish_line(
    coordinator: Any,
    run: _StreamRun,
    line: dict[str, Any],
    *,
    sanitize_act_fn: Callable[..., Any] = sanitize_act,
) -> bool:
    if "act" in line and not line["act"].get("by"):
        line["act"] = sanitize_act_fn(
            line["act"],
            coordinator.acting_menu,
            line_index=line.get("index", 0),
            character=coordinator.character_name,
            current_pose=run.current_pose,
        )
        _settle_pose(coordinator, run, line)
        if coordinator.acting_menu is not None:
            _add_motion(run, line)
        if "pose" in line["act"]:
            run.current_pose = line["act"]["pose"]
        _follow_player_move(coordinator, run, line)
        scene = line["act"].get("scene") or line["act"].get("place")
        if isinstance(scene, str) and scene:
            if scene == run.current_scene:
                line["act"].pop("scene", None)
                line["act"].pop("place", None)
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
        run.move_added = False
        run.pose_changes = 0
        run.pose_left = None
        run.motion_used = False
        run.line_generation = generation
        run.lead_voice_queued = False
        run.tts_pipe.reset_lead_line()


# A reply that keeps changing pose looks restless.
MAX_POSE_CHANGES: int = 2

# ADV frontend (`line_player.js` / `StreamAudioController.playLine`) begins line
# playback only on final `line_audio` (once all chunks for the line finish) rather
# than incrementally streaming `audio_chunk`, so serializing 2 TTS calls for a
# single lead line increases real playable TTFA and creates a prosody seam.
# Keep `split_lead_voice_clauses` intact for future true incremental playback.
ENABLE_LEAD_CLAUSE_SPLIT: bool = False


def plan_line_tts_jobs(
    run: _StreamRun,
    raw_ja: str,
    *,
    enable_clause_split: bool | None = None,
    chinese: bool = False,
) -> tuple[list[tuple[str, bool, str | None]], bool]:
    """Plans TTS jobs for one structured line: splits only the first voiced line when long.

    Returns ``(jobs, is_lead_line)`` where each job is ``(clause_text, has_normalized, normalized_text)``.
    Precomputed ``normalized_text`` avoids redundant ``normalize_japanese_for_tts`` calls in the worker.
    """
    if run.lead_voice_queued:
        return [(raw_ja, False, None)], False
    if not raw_ja or not raw_ja.strip():
        return [(raw_ja, True, None)], False

    split_enabled = ENABLE_LEAD_CLAUSE_SPLIT if enable_clause_split is None else enable_clause_split
    if not split_enabled:
        cleaned = run.tts_pipe.normalize_vocal_sentence(raw_ja, chinese=chinese)
        if cleaned is not None:
            run.lead_voice_queued = True
            return [(raw_ja, True, cleaned)], True
        return [(raw_ja, True, None)], False

    candidate_clauses = split_lead_voice_clauses(raw_ja)
    if len(candidate_clauses) == 2:
        norm_head = run.tts_pipe.normalize_vocal_sentence(candidate_clauses[0], chinese=chinese)
        norm_tail = run.tts_pipe.normalize_vocal_sentence(candidate_clauses[1], chinese=chinese)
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
        whole_norm = run.tts_pipe.normalize_vocal_sentence(raw_ja, chinese=chinese)
        if whole_norm is not None:
            run.lead_voice_queued = True
            return [(raw_ja, True, whole_norm)], True
        return [(raw_ja, True, None)], False

    cleaned = run.tts_pipe.normalize_vocal_sentence(raw_ja, chinese=chinese)
    if cleaned is not None:
        run.lead_voice_queued = True
        return [(raw_ja, True, cleaned)], True
    return [(raw_ja, True, None)], False


def line_speaker(coordinator: Any, act: dict[str, Any] | None) -> Any | None:
    """The profile whose voice says a line: the guest's for the guest's lines, else the character's."""
    guest = getattr(coordinator, "guest", None)
    return guest if guest is not None and (act or {}).get("by") else coordinator.active_prof


def _has_no_voice(coordinator: Any, speaker: Any | None) -> bool:
    if speaker is coordinator.active_prof:
        return bool(getattr(coordinator, "tts_disabled", False))
    return is_text_only_profile(speaker)


def line_chunk_options(
    coordinator: Any,
    run: _StreamRun,
    chunk_index: int,
    sentence: str,
    normalized_text: str,
    *,
    emotion: str | None,
    text_lang: str | None,
    is_lead_line: bool | None,
    speaker: Any | None = None,
) -> dict[str, Any]:
    """Synthesis options for one sentence; ``emotion`` is the line's own, or None in a plain reply."""
    options = run.text_pipe.get_dynamic_tts_options(
        base_options=coordinator.tts_options,
        adaptive_enabled=bool(coordinator.ai_adaptive_voice),
        sentence_text=sentence,
        # Prosody follows the line being voiced, not the reply's lead emotion.
        emotion_override=emotion,
    )
    if emotion is not None:
        options["emotion"] = emotion
    if text_lang:
        options["text_lang"] = text_lang
    if speaker is not None and speaker is not coordinator.active_prof:
        options.pop("voice_profile_id", None)
        options.pop("character_name", None)
    return run.tts_pipe.prepare_chunk_options(
        options,
        speaker or coordinator.active_prof,
        chunk_index,
        sentence,
        normalized_text=normalized_text,
        is_lead_line=is_lead_line,
    )


def start_lead_voice_early(coordinator: Any, run: _StreamRun) -> None:
    """Voice the lead line as soon as its text and emotion are written.

    The model still has the line's act (face, pose, motion) to write, which the voice does
    not need. The line is published and queued as usual once it closes.
    """
    if run.lead_voice_queued or ENABLE_LEAD_CLAUSE_SPLIT:
        return
    line = run.parser.line_scanner.take_open_line()
    if line is None:
        return
    speaker = line_speaker(coordinator, line.act)
    if _has_no_voice(coordinator, speaker):
        return
    chinese = is_line_in_chinese(line.zh, line.ja, chinese_voice=speaks_chinese(speaker))
    normalized = run.tts_pipe.normalize_vocal_sentence(line.ja, chinese=chinese)
    if normalized is None:
        return
    options = line_chunk_options(
        coordinator, run, run.chunk_counter, line.ja, normalized,
        emotion=line.emotion,
        text_lang="zh" if chinese else None,
        is_lead_line=True,
        speaker=speaker,
    )
    run.tts_pipe.start_early_voice(line.ja, run.chunk_counter, options)


async def queue_lines(coordinator: Any, run: _StreamRun) -> None:
    """Publish completed lines before queueing synthesis jobs (splitting long lead lines into 2 clauses)."""
    await coordinator._adopt_reply_generation(run)
    for line in run.parser.normalized_lines(start_index=len(run.lines)):
        index = line["index"]
        generation = run.parser.reply_generation
        speaker = line_speaker(coordinator, line["act"])
        if _has_no_voice(coordinator, speaker):
            state = coordinator._line_audio_state(run, index)
            state["generation"] = generation
            state["pending"] = 0
            state["sealed"] = True
            await coordinator._publish_line(run, line)
            run.profiler.record_first_sentence()
            await coordinator._try_emit_line_audio(run)
            continue
        chinese = is_line_in_chinese(line["zh"], line["ja"], chinese_voice=speaks_chinese(speaker))
        planned_jobs, is_lead_line = coordinator._plan_line_tts_jobs(run, line["ja"], chinese=chinese)
        state = coordinator._line_audio_state(run, index)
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
                "settled": False,
                "chunk": None,
                "error": None,
                "generation": generation,
            }
        await coordinator._publish_line(run, line)
        run.profiler.record_first_sentence()
        enqueued_at = time.perf_counter()
        for clause_text, has_normalized, normalized_text in planned_jobs:
            item: dict[str, Any] = {
                "line": index,
                "ja": clause_text,
                "emotion": line["emotion"],
                "generation": generation,
                "enqueued_at": enqueued_at,
                "is_lead_line": is_lead_line,
                "speaker": speaker,
            }
            if has_normalized:
                item["normalized_text"] = normalized_text
            if chinese:
                # The voice speaks Chinese, or the model wrote Chinese into ja; plain replies do the same.
                item["text_lang"] = "zh"
            if not await coordinator._put_with_cancel(
                run.tts_queue, item, run.cancel_event, run.shutdown_event,
            ):
                return


async def queue_sentences(
    coordinator: Any,
    run: _StreamRun,
    chunks: list[str],
    *,
    raw_chinese: str | None = None,
) -> None:
    """Queue fallback sentence chunks for TTS when no structured lines are scanned."""
    if getattr(coordinator, "tts_disabled", False):
        return
    for chunk in chunks:
        if not chunk:
            continue
        if run.fallback_speaker_checked_gen != run.parser.reply_generation:
            run.fallback_speaker_checked_gen = run.parser.reply_generation
            zh_ref = raw_chinese if raw_chinese is not None else run.parser.chinese_extracted
            _, chunk = strip_speaker_label(zh_ref, chunk, coordinator.character_name)
            if not chunk:
                continue
        run.profiler.record_first_sentence()
        c_idx = run.chunk_counter
        run.chunk_counter += 1
        run.chunk_line_map[c_idx] = None
        run.chunk_results[c_idx] = {
            "settled": False,
            "chunk": None,
            "error": None,
            "generation": run.parser.reply_generation,
        }
        if not await coordinator._put_with_cancel(
            run.tts_queue,
            (chunk, run.parser.reply_generation, run.parser.voice_text_lang(chunk), time.perf_counter()),
            run.cancel_event,
            run.shutdown_event,
        ):
            return


def note_reply_progress(
    run: _StreamRun,
    stage: str,
    *,
    min_interval_seconds: float = REPLY_PROGRESS_MIN_INTERVAL_SECONDS,
) -> None:
    """Queues one generic in-progress frame, at most once per few seconds."""
    now = time.monotonic()
    if now - run.last_progress_at < min_interval_seconds:
        return
    try:
        run.event_queue.put_nowait({"event": "progress", "data": {"stage": stage}})
    except asyncio.QueueFull:
        return
    run.last_progress_at = now


async def note_voice_tail(coordinator: Any, run: _StreamRun) -> None:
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
    await coordinator._put_with_cancel(
        run.event_queue,
        {"event": "progress", "data": {"stage": "voice"}},
        run.cancel_event,
        run.shutdown_event,
    )


async def run_tts_worker(coordinator: Any, run: _StreamRun) -> None:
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
                        coordinator._settle_chunk(run, chunk_index)
                    chunk_index += 1
                    continue

                if line_item is not None and "normalized_text" in line_item:
                    cleaned_sentence = line_item["normalized_text"]
                else:
                    cleaned_sentence = tts_pipe.normalize_vocal_sentence(sentence, chinese=text_lang == "zh")
                if cleaned_sentence is None:
                    logger.debug("Skipping non-vocal sentence chunk: '%s'", sentence)
                    async with run.line_audio_lock:
                        coordinator._settle_chunk(run, chunk_index)
                    await coordinator._try_emit_line_audio(run)
                    chunk_index += 1
                    continue

                if cancel_event and cancel_event.is_set():
                    break

                chunk_opts = line_chunk_options(
                    coordinator, run, chunk_index, sentence, cleaned_sentence,
                    emotion=line_item["emotion"] if line_item is not None else None,
                    text_lang=text_lang,
                    is_lead_line=line_item.get("is_lead_line") if line_item is not None else None,
                    speaker=line_item.get("speaker") if line_item is not None else None,
                )
                if not await coordinator._put_with_cancel(event_queue, {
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
                await coordinator._put_with_cancel(event_queue, {
                    "event": "voice_job", "data": {"index": chunk_index, "status": "finished"},
                }, cancel_event, run.shutdown_event)
                if item_gen < run.obsolete_before:
                    async with run.line_audio_lock:
                        coordinator._settle_chunk(run, chunk_index)
                    chunk_index += 1
                    continue
                L = run.chunk_line_map.get(chunk_index)
                if err_str:
                    await coordinator._put_with_cancel(event_queue, {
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
                    await coordinator._put_with_cancel(event_queue, {
                        "event": "audio_chunk",
                        "data": payload,
                        "_generation": item_gen,
                    }, cancel_event, run.shutdown_event)
                # Keep the chunk pending through event-queue backpressure:
                # a producer must not enqueue line_audio ahead of audio_chunk.
                # Share the line-audio lock with fallback binding so a chunk
                # cannot settle between "not yet settled" and its line assignment.
                async with run.line_audio_lock:
                    coordinator._settle_chunk(
                        run, chunk_index, chunk=chunk_data,
                        error=err_str or ("TTS synthesis returned no audio" if not chunk_data else None),
                    )
                await coordinator._try_emit_line_audio(run)
                chunk_index += 1
            finally:
                tts_queue.task_done()
    except asyncio.CancelledError:
        logger.debug("TTS worker received CancelledError, exiting worker loop.")
    except Exception as exc:
        logger.exception("TTS worker failed")
        await coordinator._put_with_cancel(event_queue, {
            "event": "error", "data": {"error": sanitize_error_detail(exc) or "TTS worker failed"},
        }, cancel_event, run.shutdown_event)
    finally:
        await coordinator._put_with_cancel(event_queue, _SENTINEL, cancel_event, run.shutdown_event)


async def run_llm_producer(coordinator: Any, run: _StreamRun) -> None:
    """Producer task streaming LLM tokens, extracting sentences, and feeding TTS and event queues."""
    cancel_event = run.cancel_event
    llm_pipe = run.llm_pipe
    text_pipe = run.text_pipe
    profiler = run.profiler
    event_queue = run.event_queue
    tts_queue = run.tts_queue
    t_start = run.t_start
    profiler.reasoning_effort = coordinator.reasoning_effort

    def note_progress(stage: str) -> None:
        if stage == "thinking":
            profiler.record_thinking()
        coordinator._note_reply_progress(run, stage)

    hook_token = bind_stream_progress_hook(note_progress)
    usage_token = bind_stream_usage(run.usage)
    try:
        async for token in llm_pipe.stream_tokens():
            if cancel_event and cancel_event.is_set():
                break
            delta_ch, completed_sentences, current_emo = text_pipe.feed_token(token)
            if run.parser.is_thinking:
                note_progress("thinking")
            if delta_ch or run.parser.line_scanner.format == "lines":
                # A line's text only arrives once the whole line is written.
                profiler.record_llm_first_token()
                if run.ttft_ms == 0.0:
                    run.ttft_ms = (time.perf_counter() - t_start) * 1000.0
            if delta_ch:
                await coordinator._adopt_reply_generation(run, has_reply=True)
                ok = await coordinator._put_with_cancel(event_queue, {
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
                await coordinator._queue_lines(run)
                start_lead_voice_early(coordinator, run)
            elif completed_sentences:
                await coordinator._adopt_reply_generation(run, has_reply=True)
                await coordinator._queue_sentences(run, completed_sentences)

        full_ch, full_ja, rem_ch, rem_sentences, final_emo = text_pipe.finalize()
        if (full_ch or "").strip() or (full_ja or "").strip():
            await coordinator._adopt_reply_generation(run, has_reply=True)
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
            full_ch, full_ja = strip_speaker_label(full_ch, full_ja, coordinator.character_name)
            if rem_ch == raw_fallback_ch:
                rem_ch = full_ch
        run.final_result["chinese"] = full_ch
        run.final_result["japanese"] = full_ja
        if rem_ch and not (cancel_event and cancel_event.is_set()):
            profiler.record_llm_first_token()
            if run.ttft_ms == 0.0:
                run.ttft_ms = (time.perf_counter() - t_start) * 1000.0
            await coordinator._put_with_cancel(event_queue, {
                "event": "text",
                "data": {
                    "delta_chinese": rem_ch,
                    "emotion": final_emo,
                },
                "_generation": run.parser.reply_generation,
            }, cancel_event, run.shutdown_event)
        if not (cancel_event and cancel_event.is_set()):
            if run.parser.line_scanner.format == "lines":
                await coordinator._queue_lines(run)
            else:
                published = await coordinator._publish_fallback_line(run, full_ch, full_ja, final_emo)
                await coordinator._queue_sentences(run, rem_sentences, raw_chinese=raw_fallback_ch)
                if published and not (cancel_event and cancel_event.is_set()):
                    await coordinator._bind_fallback_chunks(run)
                    async with run.line_audio_lock:
                        coordinator._line_audio_state(run, 0)["sealed"] = True
                    await coordinator._try_emit_line_audio(run)
            run.reply_complete = True
            await coordinator._note_voice_tail(run)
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
                    p_ch, p_ja = strip_speaker_label(p_ch, p_ja, coordinator.character_name)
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
            await coordinator._adopt_reply_generation(run, has_reply=True)
            await coordinator._put_with_cancel(event_queue, {
                "event": "text",
                "data": {"delta_chinese": rem_ch, "emotion": rem_emo},
                "_generation": run.parser.reply_generation,
            }, cancel_event, run.shutdown_event)
        # Provider and connection failures reach the user as a Chinese next step
        # (missing key, private endpoint, quota...) instead of the raw upstream text.
        payload = chat_error_payload(
            exc,
            provider_id=coordinator.actual_provider_id,
            api_key_configured=getattr(
                coordinator.adapter,
                "api_key_configured",
                bool(str(getattr(coordinator.adapter, "api_key", "") or "").strip()),
            ),
        )
        if run.truncation_error is not None and run.lines:
            # The lines on the stage are complete and kept. Let their voice finish first.
            run.held_error = {"event": "error", "data": payload}
        else:
            await coordinator._put_with_cancel(
                event_queue, {"event": "error", "data": payload}, cancel_event, run.shutdown_event,
            )
    finally:
        reset_stream_progress_hook(hook_token)
        reset_stream_usage(usage_token)
        await coordinator._put_with_cancel(tts_queue, None, cancel_event, run.shutdown_event)
        await coordinator._put_with_cancel(event_queue, _SENTINEL, cancel_event, run.shutdown_event)
